"""Install public frontend assets; never expose controller settings or credentials."""
import hashlib
import json
import os
import math
from pathlib import Path

from heating_ui_assets import DIGEST, SOURCE, VERSION
from heating_model import BOUNDS, DEFAULT_MODEL, number
from heating_fallback import validate_inlet_config
from datetime import datetime, timedelta
from heating_model import comfort_at, local_boundary


def forecast_for_panel(forecast):
    """Compact display projection; control and replay keep the original intervals."""
    intent=forecast.get('intended_night_plan')
    display=intent or forecast
    curve=[{k:v for k,v in row.items() if k not in ('heat_segments','_fine','comfort_zone')}
        for row in display.get('curve',[])]
    sessions=[]
    for row in sorted(display.get('heat_segments',[]),key=lambda s:s['start']):
        last=sessions[-1] if sessions else None
        if (last and abs(row['start']-last['end'])<=.001 and
                (last.get('adaptive_auto') in (True,'true','on'))==(row.get('adaptive_auto') in (True,'true','on')) and
                (last.get('conditional') in (True,'true','on'))==(row.get('conditional') in (True,'true','on'))):
            if number(last.get('kwh')) is not None and number(row.get('kwh')) is not None:
                last['kwh']+=row['kwh']
                last['power_kw']=round(last['kwh']*3600/(row['end']-last['start']),4)
            else:last.pop('kwh',None);last.pop('power_kw',None)
            last['end']=row['end']
        else:sessions.append(dict(row))
    reserve=forecast.get('morning_reserve')
    if isinstance(reserve,dict):
        reserve={k:v for k,v in reserve.items() if k not in ('search_passes','binding_constraints','search_check_key','search_limitation')}
    return dict(curve=curve,heat_segments=sessions,morning_reserve=reserve,
                energy=display.get('energy'),minimum=display.get('minimum'),intended_night_heat=intent is not None)


def _comfort_bands(now,settings,finish):
    """Display-only [end, lower, upper] runs in the forecast's own local time."""
    if 'night_target' not in settings:
        return []
    cuts={finish}
    for day in range((datetime.fromtimestamp(finish,now.tzinfo).date()-now.date()).days+1):
        for value in (settings.get('sleep_start','23:00'),settings.get('sleep_end','07:00')):
            boundary=local_boundary(now.date()+timedelta(days=day),value,now.tzinfo)
            ts=boundary.timestamp()
            # A skipped or repeated wall time cannot be shown as one exact cut.
            if boundary.strftime('%H:%M')!=value[:5] or boundary.replace(fold=1).timestamp()!=ts:
                return []
            if now.timestamp()<ts<finish:
                cuts.add(ts)
    return [[ts,*comfort_at(datetime.fromtimestamp(ts-.001,now.tzinfo),settings)[1:3]]
            for ts in sorted(cuts)]


def forecast_outlook_for_panel(forecast,now,settings):
    """Expose already computed lookahead; no extra search or invented sessions."""
    intent=forecast.get('intended_night_plan')
    rows=intent['outlook'] if intent else forecast.get('_calculation_curve') or forecast.get('curve') or []
    points=[]
    for row in rows:
        target,lower,upper,_=comfort_at(datetime.fromtimestamp(row['ts']-.001,now.tzinfo),settings)
        points.append([row['ts'],row['temperature'],lower,upper,target])
    segments=intent['outlook_segments'] if intent else [s for r in rows for s in r.get('heat_segments',[])]
    sessions=forecast_for_panel(dict(heat_segments=segments))['heat_segments']
    finish=points[-1][0] if points else now.timestamp()
    weather_until=number(forecast.get('weather_known_until'))
    return dict(comfort_bands=_comfort_bands(now,settings,max(finish,now.timestamp()+48*3600)),
        curve=points,heat_segments=[[s['start'],s['end'],1 if s.get('conditional') in (True,'true','on') else 0,*([1] if s.get('adaptive_auto') else [])] for s in sessions],
        weather_complete=weather_until is not None and weather_until>=finish-3600,
        weather_missing_minutes=round(max(0.,finish-weather_until)/60,1) if weather_until is not None else None,
        planned_kwh=round(sum(r.get('kwh',0.) for r in rows),3),
        minimum=min((r['temperature'] for r in rows),default=None),
        horizon_hours=round((points[-1][0]-now.timestamp())/3600,2) if points else 0.,
        created_at=now.isoformat(),plan_id=forecast.get('plan_id'),
        assumption='Номінальний прогноз із умовним AUTO.' if intent else 'Той самий план і поточні припущення; невідомі погода та мережа умовні.')

ENTITY_KEYS = (
    'room', 'return', 'outside', 'fan', 'weather', 'energy', 'target', 'lower', 'upper',
    'night_target', 'night_lower', 'night_upper', 'sleep_start', 'sleep_end', 'start', 'end',
    'monthly_budget', 'session_limit', 'native_setpoint', 'mode', 'strategy', 'armed',
    'restore_once', 'fan_control', 'fan_mode', 'fan_speed', 'fan_night_limit', 'fan_intense_speed',
    'ai_auto_apply', 'ai_report', 'rollback', 'fan_backup',
)


# Public allowlist; no paths, credentials, entity remapping or actuation permissions.
_SYSTEM_ROWS = (
    ('risk_cold_delta','Графік і прогноз','Холодний стрес-сценарій',2,0,10,.5,'°C','На скільки холодніша погода в окремій перевірці плану. Сценарій не підміняє погоду й не додає команди нагріву.'),
    ('risk_blackout_short_minutes','Графік і прогноз','Коротке аварійне відключення',60,5,240,5,'хв','Гіпотетична втрата останніх хвилин нічного живлення за невідомого/аварійного графіка. Це перевірка без перепланування, не прогноз аварії.'),
    ('risk_blackout_long_minutes','Графік і прогноз','Довге аварійне відключення',120,5,480,5,'хв','Другий стрес-сценарій. Не гарантує комфорт за довшого blackout і не дозволяє денний нагрів поза обраною політикою.'),
    ('outage_max_age','Графік і прогноз','Свіжість даних Svitlo',10800,300,21600,60,'с','Максимальний вік updated. 10800 с = 3 години. Старіші дані дають unknown; фізичний стан мережі перевіряється окремо.'),
    ('outage_advance_limit','Графік і прогноз','Ліміт завчасного нагріву',180,0,360,5,'хв','Максимальне перенесення нагріву перед відключенням поза дозволеним вікном. Застосовується лише за чинними перевірками комфорту й відомої мережі.'),
    ('day_insurance_kwh','Графік і прогноз','Ліміт страхового догріву',3.,1,9,.5,'кВт·год','Межа для одного денного сеансу за максимальною потужністю котла.'),
    ('day_insurance_deficit','Графік і прогноз','Поріг денного дефіциту',.5,.1,3,.1,'°C·год','Мінімальний прогнозований денний дефіцит для розгляду страхового догріву.'),
    ('morning_min_minutes','Графік і прогноз','Мінімальний ранковий сеанс',30,5,30,5,'хв','Мінімальна тривалість ранкового сеансу за наявності потреби в теплі; не змушує котел гріти без потреби.'),
    ('weather_max_age','Графік і прогноз','Свіжість погодинної погоди',10800,300,10800,60,'с','Вік останнього отриманого прогнозу. Після цієї межі використовується чинний резервний розрахунок без погодинних даних.'),
    ('room_max_age','Датчики','Свіжість кімнатного датчика',14400,300,14400,60,'с','Верхня межа віку саме температури, не вологості. За достатньої історії попередження діє після 1,5 типового інтервалу звітів, непридатність — після 3 інтервалів, але не пізніше цієї межі. Резерв потребує свіжого термостата й підтвердженого зміщення.'),
    ('thermostat_temperature_max_age','Датчики','Свіжість резервної температури',5400,300,14400,60,'с','Граничний вік звіту термостата для резервної температури. Потрібне також підтверджене зміщення, не старше доби. Не змінює перевірку прийняття команд термостатом.'),
    ('return_max_age','Датчики','Свіжість датчика обратки',1200,60,1200,60,'с','Після цього віку датчик не вважається придатним для автоматичного керування. Верхня межа залишається 20 хвилин.'),
    ('fireplace_max_age','Датчики','Свіжість датчика каміна',14400,300,14400,60,'с','Застарілий датчик не може створювати автоматичний запит циркуляції.'),
    ('fire_ignite_delta','Камін','Різниця для розпалювання',2,0,5,.1,'°C','Температура каміна мінус температура кімнати. Разом із додатним трендом визначає розпалювання; сама фаза не запускає вентилятор.'),
    ('fire_start_delta','Камін','Запуск корисного тепла',5,2,15,.1,'°C','Від цієї різниці формується запит циркуляції. Має бути вище порогів вимкнення та швидкого згасання.'),
    ('fire_intense_delta','Камін','Інтенсивне горіння',10,5,30,.1,'°C','Від цієї різниці вдень обирається рівень 3, якщо тренд не вказує на згасання.'),
    ('fire_stop_delta','Камін','Різниця для вимкнення',3,1,10,.1,'°C','Нижче цього порога починається безперервна витримка вимкнення. Повернення до порога скидає таймер.'),
    ('fire_fast_stop_delta','Камін','Різниця швидкого вимкнення',4,1,15,.1,'°C','Нижче цього перепаду та за сильного негативного тренду запит знімається без витримки.'),
    ('fire_ignite_slope','Камін','Тренд розпалювання',.8,0,5,.1,'°C/год','Тренд має бути більшим за це значення, щоб позначити розпалювання за достатньої різниці температур.'),
    ('fire_fade_slope','Камін','Тренд згасання',-.8,-5,0,.1,'°C/год','Тренд нижче цього значення позначає згасання й повертає денну інтенсивну швидкість до стандартної.'),
    ('fire_fast_stop_slope','Камін','Сильне охолодження',-2,-10,-.1,.1,'°C/год','Тренд не вище цієї межі разом із низькою різницею температур знімає запит одразу.'),
    ('fire_cooldown_seconds','Камін','Витримка вимкнення',300,60,600,15,'с','Безперервний час нижче порога вимкнення; 300 с = 5 хвилин. Прогалини вимірювань не зараховуються.'),
    ('fire_trend_seconds','Камін','Вікно оцінки тренду',1800,300,3600,60,'с','Глибина історії різниці температур для оцінки тренду. При короткій історії зберігається чинне згладжування.'),
    ('fire_continuity_seconds','Камін','Допустима перерва вимірів',90,30,90,15,'с','Більша перерва скидає відлік безперервного низького перепаду. Не змінює період controller tick.'),
)
SYSTEM_FIELDS = [dict(key=k,group=g,label=label,default=default,min=lo,max=hi,step=step,
                      unit=unit,help=help_,target='config',kind='number')
                 for k,g,label,default,lo,hi,step,unit,help_ in _SYSTEM_ROWS]
SYSTEM_FIELDS += [dict(key=k,group='Циркуляція',label=label,default=default,target='config',kind='time',
                       help='Час місцевої зони Home Assistant. Межі мають відрізнятися; в нічному вікні рівень 1 має пріоритет над інтенсивним горінням.')
                  for k,label,default in [('fan_night_start','Початок нічної циркуляції','23:00'),
                                          ('fan_night_end','Кінець нічної циркуляції','07:00')]]
_MODEL_HELP = {
    'floor_air':('Передавання тепла в кімнату','Вплив різниці між еквівалентною температурою накопиченого тепла та кімнатою. Більше значення — швидша передача тепла.'),
    'room_loss':('Тепловтрати кімнати','Вплив різниці між кімнатою й вулицею. Більше значення — швидше прогнозоване охолодження.'),
    'floor_decay':('Охолодження накопиченого тепла','Темп зменшення запасу тепла. Обратка є індикатором запасу, а не температурою поверхні підлоги.'),
    'heat_gain':('Накопичення тепла від котла','Вплив виміряної потужності котла на еквівалентний тепловий запас.'),
    'fire_gain':('Вплив тепла каміна','Внесок різниці температур каміна та кімнати в прогноз температури. Не змінює пороги циркуляції.'),
}
SYSTEM_FIELDS += [dict(key=k,group='Теплова модель',label=_MODEL_HELP[k][0],
                      help=_MODEL_HELP[k][1]+' Зміна проходить чинну перевірку моделі на історії; без достатніх даних може бути відхилена. Попередню модель можна відновити.',
                      default=DEFAULT_MODEL[k],min=lo,max=hi,step=.0001,unit='',target='model',kind='number')
                  for k,(lo,hi) in BOUNDS.items()]
SYSTEM_FIELDS += [dict(key='boiler_power_mode',group='Котел і вимірювання',label='Режим на котлі',
    default='unconfirmed',target='config',kind='select',options={'unconfirmed':'Не підтверджено','fixed_3':'3 кВт','fixed_6':'6 кВт','fixed_9':'9 кВт','auto':'Авто — котел обирає потужність'},
    help='Вкажіть режим, який ви виставили на самому котлі. Цей вибір не перемикає котел. Фіксована номінальна потужність допускає внутрішні відсічення; авто навчається окремо.')]

SYSTEM_FIELDS += [dict(key='power_measurement_policy',group='Котел і вимірювання',label='Перевірка вимірювань',default='legacy',target='config',kind='select',options={'legacy':'Попередній алгоритм + shadow A/B','audited':'Узгоджені A/B; непевні дані — unknown'},help='Узгоджені A/B перевіряють кожний timestamp і не оцінюють котел за порогом фази чи запитом термостата. За відсутності даних контролер використовує чинний безпечний резерв. Новий окремий облік якості не переписує старі кВт·год.')]
SYSTEM_FIELDS += [dict(key='power_partial_reserve',group='Котел і вимірювання',label='Резерв при втраті одного лічильника',default='disabled',target='config',kind='select',options={'disabled':'Штатний auto при втраті обліку','enabled':'Продовжити орієнтовний план'},help='Для чинного балансу: загальний ввід, три споживчі групи й GRID інвертора. Справні складові віднімаються; за однієї невідомої групи залишок є лише верхньою межею. План використовує припущення фізичного fixed_3/6/9 і запит термостата. Невідомі Вт та кВт·год не стають виміряними, не навчають модель і не додають тепла до запасу підлоги. Дві несправні групи, втрата вводу/GRID, невідомий режим або несвіжі дані залишають штатний auto. Точність енергії у резерві не підтверджена.')]
SYSTEM_FIELDS += [dict(key='power_phase_topology',group='Котел і вимірювання',label='Підтверджена схема фаз · JSON',default={'verified':False,'phases':[]},target='config',kind='json',help='Для кожної з 3 фаз: input, loads [{entity, physical_id}], background_w і uncertainty_w. GRID інвертора включіть як одне підписане навантаження на підтвердженій фазі. physical_id має бути єдиним для двох інтеграцій того самого приладу. verified=true лише після перевірки реального розміщення лічильників. Непідтверджена схема не застосовується.')]
SYSTEM_FIELDS += [dict(key='outage_missing_policy',group='Електромережа',label='Сумісність політики графіка',default='unknown',target='config',kind='select',options={'assume_available':'Перевіряти відсутність обмежень','unknown':'Залишати невизначеність'},help='Старий параметр збережено для сумісності. Жоден його варіант не перетворює недоступне чи застаріле джерело на підтверджене світло. Нормальний режим потребує свіжого позитивного підтвердження Svitlo; частковий графік залишається умовним.')]
SYSTEM_FIELDS += [dict(key='power_accounting_method',group='Котел і вимірювання',label='Джерело обліку котла',default='legacy',target='config',kind='select',options={'legacy':'Попередній баланс','inlet':'Ввід: основний і резервний баланс','kws':'KWS · прямий фазовий вимір і лічильник'},help='Основний метод віднімає три групи лічильників і Deye GRID; локальні та хмарні дублікати є альтернативами. Резерв віднімає окремі неперекривні прилади, перевіряє фази вводу, запит і режим котла. Номінальні 3/6/9 кВт — розрахунок, не незалежний вимір. Старий лічильник зберігається.'),
    dict(key='power_inlet_config',group='Котел і вимірювання',label='Ввід і неперекривні споживачі · JSON',default={},target='config',kind='json',help='total — загальна активна потужність; phases — три фазові потужності цього вводу. loads: physical_id, entities (локальний сенсор і його резервні дублікати), signed для GRID Deye, phase 0/1/2 або null. Прилад віднімається один раз. Optional groups: три групові лічильники з physical_id/entities. Основний метод не віднімає loads повторно, крім signed GRID. heartbeats: сенсор потужності → список напруг того самого приладу; лише тихі 0–50 Вт можуть лишатися явно утриманою оцінкою за свіжої напруги, не свіжим виміром. Не додавайте LOAD/АКБ та прилади всередині вже врахованої гілки GRID. Невідомі фази перевіряються перебором; відсутні чи застарілі значення не замінюються нулем.')]
SYSTEM_FIELDS += [dict(key='kws_auto_restore',group='Котел і вимірювання',label='Автовідновлення реле KWS',default='disabled',target='config',kind='select',options={'disabled':'Вимкнено','enabled':'Одна безпечна спроба після відключення'},help='Одна безпечна спроба після підтвердженого зникнення мережі або аварії напруги, якщо раніше реле було ON. Чекає нормальних свіжих показів усіх фаз, відсутності аварії, підтвердження OFF термостата та штатної затримки. Не залежить від плану. Ручне OFF, невідомий стан мережі або незнята аварія блокують відновлення; повторних спроб немає.')]
SYSTEM_FIELDS += [
    dict(key='voltage_thermostat_protection',group='Котел і вимірювання',label='Захист термостата за напругою',default='enabled',
         target='config',kind='select',options={'enabled':'Увімкнено','disabled':'Вимкнено'},
         help='Додаткове раннє вимкнення термостата при виході напруги за захисні межі в ручному керуванні або спостереженні. Вимкнення цієї опції не скасовує власний захист напруги автоматичного керування, апаратний захист KWS та обов’язкові аварійні зупинки.'),
    dict(key='voltage_thermostat_restore',group='Котел і вимірювання',label='Автовідновлення режиму термостата',default='disabled',
         target='config',kind='select',options={'enabled':'Увімкнено','disabled':'Вимкнено'},
         help='Після підтвердженого захисного вимкнення термостата та стабілізації напруги відновлює попередній режим HEAT або AUTO в ручному керуванні, спостереженні або при вимкненому дозволі звичайних команд, якщо інші захисти дозволяють. Не втручається в активне автоматичне планування. Ручне втручання скасовує відновлення. Це не автовідновлення реле KWS.')]
SYSTEM_FIELDS += [dict(key='kws_reset_delay',group='Котел і вимірювання',label='Підтвердження готовності KWS',default=120,min=120,max=900,step=15,unit='с',help='Програмна затримка після підтвердження безпечної напруги та зв’язку KWS. Мінімум 120 с; якщо апаратна затримка довша, діє довша. Не змінює апаратне реле, пороги напруги чи захисти.',target='config',kind='number')]
SYSTEM_FIELDS += [dict(key='day_insurance',group='Графік і прогноз',label='Страховий денний догрів',
                      default='disabled',target='config',kind='select',
                      options={'disabled':'Вимкнено','enabled':'Дозволено'},
                      help='Один сеанс за підтвердженого графіка після оптимізації нічного нагріву.'),
                  *[dict(key=key,group='Графік і прогноз',label=label,default=value,
                         target='config',kind='time',help='Локальний час дозволеного денного догріву.')
                    for key,label,value in (('day_insurance_start','Денний догрів від','10:00'),
                                            ('day_insurance_end','Денний догрів до','20:00'))]]
SYSTEM_DEFAULTS={f['key']:f['default'] for f in SYSTEM_FIELDS if f['target']=='config'}
SYSTEM_FIXED = (
    ('forecast_hours','Горизонт прогнозу',24,'год','Фіксований горизонт чинного планувальника. Ця панель не змінює алгоритм прогнозування.'),
    ('weather_tolerance','Допуск покриття погоди',3600,'с','Один погодинний інтервал. Більший дефіцит показує попередження; ця діагностична константа не редагується.'),
    ('boiler_min_on','Мінімальна робота котла',600,'с','Чинний захист від частих перемикань; аварійна зупинка має пріоритет. Не редагується з панелі.'),
    ('boiler_min_off','Пауза між запусками котла',900,'с','Чинний захист повторного запуску. Не редагується з панелі.'),
    ('fan_retry','Повтор команди вентилятора',30,'с','Обмеження повторів команд, включно з повтором після помилки. Збережено як системний захист.'),
    ('inverter_fresh','Свіжість інвертора',90,'с','Незмінний захист фактичної доступності живлення. Графік Svitlo не замінює цю перевірку.'),
    ('grid_input_fresh','Свіжість вхідної мережі',300,'с','Незмінний захист фактичного grid monitoring. Не налаштовується через панель.'),
    ('return_limit','Межа теплового запасу в прогнозі',50,'°C','Чинна верхня межа еквівалентної температури, не температура поверхні підлоги. Не редагується з панелі.'),
)


def system_values(cfg):
    return {k:cfg.get(k,v) for k,v in SYSTEM_DEFAULTS.items()}


def system_fields(cfg,model):
    fields=[dict(f,value=(model if f['target']=='model' else cfg).get(f['key'],f['default'])) for f in SYSTEM_FIELDS]
    fields.extend(dict(key=k,group='Системні захисти',label=label,value=value,unit=unit,
                       help=help_,kind='readonly',target='fixed') for k,label,value,unit,help_ in SYSTEM_FIXED)
    return fields


def validate_system_settings(values,cfg,model):
    """Validate the entire draft before any mutation; keep all other configuration private."""
    import re
    if not isinstance(values,dict) or not values:
        raise ValueError('Немає змін для збереження')
    schema={f['key']:f for f in SYSTEM_FIELDS}
    clean={}
    for key,value in values.items():
        if key not in schema:
            raise ValueError('Параметр не доступний для редагування')
        field=schema[key]
        if field['kind']=='json':
            value=validate_inlet_config(value) if key=='power_inlet_config' else validate_phase_topology(value)
        elif field['kind']=='select':
            if not isinstance(value,str) or value not in field['options']:raise ValueError('Невідомий режим котла')
        elif field['kind']=='time':
            if not isinstance(value,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value):
                raise ValueError('Час має бути у форматі ГГ:ХХ')
        elif (isinstance(value,bool) or not isinstance(value,(int,float)) or
              not math.isfinite(value) or not field['min']<=value<=field['max']):
            raise ValueError(field['label']+': значення поза дозволеними межами')
        clean[key]=value
    p={**system_values(cfg),**{k:v for k,v in clean.items() if schema[k]['target']=='config'}}
    if not '07:00'<=p['day_insurance_start']<p['day_insurance_end']<='23:00':
        raise ValueError('Вікно денного догріву має бути в межах 07:00–23:00')
    if p['power_accounting_method']=='inlet' and not p['power_inlet_config']:
        raise ValueError('Спочатку задайте схему вводу та споживачів')
    if p['risk_blackout_short_minutes']>p['risk_blackout_long_minutes']:
        raise ValueError('Короткий blackout не може бути довшим за довгий')
    if not (p['fire_ignite_delta']<p['fire_start_delta']<=p['fire_intense_delta'] and
            p['fire_stop_delta']<p['fire_fast_stop_delta']<p['fire_start_delta'] and
            p['fire_fast_stop_slope']<p['fire_fade_slope']<=0<=p['fire_ignite_slope'] and
            p['fan_night_start']!=p['fan_night_end']):
        raise ValueError('Пороги каміна або межі нічного часу суперечать одне одному')
    return ({k:v for k,v in clean.items() if schema[k]['target']=='config'},
            {k:v for k,v in clean.items() if schema[k]['target']=='model'})


def project_fireplace(stamp,delta,active):
    """Display the planner's existing exp(-elapsed/7200) heat signal, not future burns."""
    if not active or delta is None or not math.isfinite(delta) or delta<=2:
        return []
    return [dict(start=stamp,end=stamp+min(86400,7200*math.log(delta/2)),estimated=True)]


def verify_installation(directory=None):
    """Reject incomplete HACS file replacement before any state or device changes."""
    root=Path(directory) if directory is not None else Path(__file__).resolve().parent
    manifest=json.loads((root/'release.json').read_text())
    modules={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.glob('heating_*.py')}
    if manifest.get('version')!=VERSION or len(modules)!=10 or modules!=manifest.get('module_hashes'):
        raise ValueError('Heating AI release is incomplete or has mixed module versions')
    return modules


def _write_changed(path, content):
    if path.exists() and path.read_text() == content:
        return
    temporary = path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(content)
    os.replace(temporary, path)


def install_panel(cfg):
    """Return runtime proof and a small entity map; errors must not stop heating."""
    if not cfg.get('ui_enabled', True):
        return None
    modules=verify_installation()
    url = cfg.get('ui_url', '/heating-ai')
    if not isinstance(url, str) or not url.startswith('/') or url.startswith('//'):
        raise ValueError('ui_url must be a local Home Assistant path')
    directory = Path(cfg.get('ui_www_dir', '/homeassistant/www/heating-ai'))
    # Do not create /homeassistant when a container does not have this mount.
    if not directory.exists() and not directory.parent.exists():
        if directory.parent.name != 'www' or not directory.parent.parent.is_dir():
            raise FileNotFoundError('Home Assistant www mount missing; configure ui_www_dir')
        directory.parent.mkdir()
    directory.mkdir(exist_ok=True)
    name = f'heating-panel-{DIGEST}.js'
    _write_changed(directory/name, SOURCE)
    _write_changed(directory/'version.json', json.dumps({'module':name,'version':VERSION}))
    # This small stable loader revalidates the version after each page reload.
    _write_changed(directory/'loader.js', "const root=new URL('.',import.meta.url);\n"
                   "const response=await fetch(new URL('version.json',root),{cache:'no-store'});\n"
                   "if(!response.ok)throw new Error('Heating AI version unavailable');\n"
                   "const {module}=await response.json();\n"
                   "if(!/^heating-panel-[a-f0-9]{16}\\.js$/.test(module))throw new Error('Invalid Heating AI module');\n"
                   "await import(new URL(module,root));\n")
    entities={key:cfg[key] for key in ENTITY_KEYS if isinstance(cfg.get(key),str) and '.' in cfg[key]}
    entities.setdefault('fan_backup','input_boolean.heating_fan_backup_verified')
    entities.setdefault('fan_intense_speed','input_number.heating_fan_intense_speed')
    return {'version': VERSION, 'ui_url': url, 'asset_digest': DIGEST,
            'source_directory': str(Path(__file__).resolve().parent),
            'module_hashes': modules, 'release_verified': True,
            'entities': entities}


def validate_phase_topology(value):
    """Only public sensor bindings and explicit wiring assertions, never secrets."""
    import re
    from heating_fallback import phase_residual
    if not isinstance(value,dict) or set(value)-{'verified','phases'} or not isinstance(value.get('verified'),bool):
        raise ValueError('Потрібні verified та phases; інших ключів немає')
    phases=value.get('phases')
    if not isinstance(phases,list) or len(phases) not in (0,3):raise ValueError('Схема містить рівно три фази або порожня')
    for phase in phases:
        if not isinstance(phase,dict) or set(phase)-{'input','loads','background_w','uncertainty_w'}:raise ValueError('Невідома структура фази')
        loads=phase.get('loads')
        if not isinstance(loads,list):raise ValueError('loads має бути списком')
        ids=[phase.get('input')]
        for load in loads:
            if not isinstance(load,dict) or set(load)!={'entity','physical_id'} or not isinstance(load['physical_id'],str) or not 1<=len(load['physical_id'])<=80:raise ValueError('Потрібні entity та physical_id навантаження')
            ids.append(load['entity'])
        if any(not isinstance(x,str) or not re.fullmatch(r'sensor\.[a-z0-9_]+',x) for x in ids):raise ValueError('Потрібні існуючі sensor entity IDs')
    if value['verified']:
        result=phase_residual(value,{},0.)
        if result.get('reason')!='missing_measurement':raise ValueError('Схема суперечлива: '+str(result.get('reason')))
    return value
