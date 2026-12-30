"""Exercise the real component with fake HA I/O; never contacts a real home."""
from functools import partial
import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'apps/heating_ai'))
from heating_ui import system_fields
from heating_model import DEFAULT_MODEL
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
ARTIFACTS=ROOT/'artifacts'


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def wait_for_chart_layout(page):
    # Mobile WebKit can apply a viewport rotation after set_viewport_size returns.
    # Wait for ResizeObserver to finish the actual layout, rather than a fixed delay.
    page.wait_for_function('''() => {
        const svg=document.querySelector('heating-ai-panel')?.shadowRoot.querySelector('.forecast-plot svg');
        if(!svg)return false;
        const box=svg.getBoundingClientRect(), label=svg.querySelector('text');
        return box.height>=240 && Math.abs(box.width-svg.viewBox.baseVal.width)<=1 &&
            parseFloat(label.getAttribute('font-size'))*label.getScreenCTM().a>=10.5;
    }''',timeout=5000)


def background_rgb(locator):
    # Canvas resolves both rgb() and modern color(srgb ...) from CSS color-mix.
    return locator.evaluate('''el=>{
        const c=document.createElement('canvas').getContext('2d');
        c.fillStyle=getComputedStyle(el).backgroundColor;c.fillRect(0,0,1,1);
        return [...c.getImageData(0,0,1,1).data].slice(0,3);
    }''')


def check_theme_and_motion(page):
    original=page.evaluate("document.body.style.cssText")
    for name,dark,ground,surface,ink,muted,accent,radius in [
        ('native-dark',True,'#111111','#1c1c1c','#e1e1e1','#aaaaaa','#80c7ef','20px'),
        ('material-dark',True,'#141218','#211f26','#e6e0e9','#cac4d0','#d0bcff','24px'),
        ('native-light',False,'#fafafa','#ffffff','#212121','#606060','#03a9f4','16px'),
        ('material-light',False,'#fef7ff','#f3edf7','#1d1b20','#49454f','#6750a4','24px'),
    ]:
        page.evaluate('''([dark,ground,surface,ink,muted,accent,radius])=>{
            Object.entries({'background':ground,'--ha-card-background':surface,
              '--primary-text-color':ink,'--secondary-text-color':muted,
              '--primary-color':accent,'--ha-card-border-radius':radius}).forEach(([k,v])=>document.body.style.setProperty(k,v));
            panel.hass={...mockHass,themes:{darkMode:dark}};
        }''',[dark,ground,surface,ink,muted,accent,radius])
        assert page.locator('.hero').evaluate('el=>getComputedStyle(el).borderRadius')==radius, name
        assert page.locator('.hero').evaluate("el=>getComputedStyle(el).backgroundImage==='none'"), name
        colors=page.locator('.hero').evaluate('''el=>{
            const c=document.createElement('canvas').getContext('2d');
            const rgb=color=>{c.fillStyle=color;c.fillRect(0,0,1,1);return [...c.getImageData(0,0,1,1).data].slice(0,3)};
            return [rgb(getComputedStyle(el).backgroundColor),rgb(getComputedStyle(el).color),rgb(getComputedStyle(el.querySelector('.hero-outside')).color)];
        }''')
        def lum(rgb):
            values=[v/255 for v in rgb]
            linear=[v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4 for v in values]
            return sum(v*k for v,k in zip(linear,[.2126,.7152,.0722]))
        for text in colors[1:]:
            a,b=sorted([lum(colors[0]),lum(text)])
            assert (b+.05)/(a+.05)>=4.5, (name,'text contrast')
        forecast=page.locator('.forecast-plot path[stroke="var(--forecast)"][stroke-dasharray]')
        assert forecast.count()==1, (name,'forecast line missing')
        assert forecast.evaluate('el=>getComputedStyle(el).stroke')!=page.locator('[data-history-line="room"]').first.evaluate('el=>getComputedStyle(el).stroke'), (name,'forecast and measured history must stay visually distinct')
        for width in (390,1440):
            page.set_viewport_size({'width':width,'height':1000})
            for tab in ('overview','settings','model'):
                page.locator(f'nav [data-tab="{tab}"]').click()
                if tab=='overview' and not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
                assert page.locator('h1').count()==1, (name,tab,'missing/duplicate page heading')
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (name,tab)
            page.locator('nav [data-tab="overview"]').click()
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            assert page.locator('.hero').evaluate('el=>getComputedStyle(el).borderRadius')==radius, (name,width)
            if name in ('material-dark','material-light'):
                page.screenshot(path=str(ARTIFACTS/f'heating-theme-{name}-{width}.png'),full_page=True)
    page.evaluate("css=>{document.body.style.cssText=css;panel.hass={...mockHass,themes:{darkMode:true}}}",original)
    page.emulate_media(reduced_motion='reduce')
    assert page.locator('nav button').first.evaluate("el=>getComputedStyle(el).transitionDuration")=='0s'
    assert page.locator('.hero').evaluate("el=>getComputedStyle(el).animationName")=='none'
    page.emulate_media(reduced_motion='no-preference')
    assert page.evaluate('calls.length===0'), 'Theme and motion checks must not actuate anything'


def check_comparison_delivery(page):
    page.locator('nav [data-tab="model"]').click()
    page.wait_for_selector('[data-comparison-line="actual"]')
    page.evaluate('window.suppressComparisonPush=true')
    page.locator('[data-comparison-days="1"]').click()
    # A real HA browser can miss a state push while the App/WebView is hidden.
    # The server has the result, but no hass setter is called in this scenario.
    page.wait_for_function('panel.comparisonPending===null',timeout=7000)
    assert page.locator('[data-comparison-line="actual"]').count()>0
    page.evaluate('window.suppressComparisonPush=false;window.pauseComparisonReply=true')
    page.locator('[data-comparison-days="30"]').click()
    page.wait_for_function('Boolean(panel.comparisonPending)')
    before=page.evaluate('comparisonRequests.length')
    page.evaluate('panel.remove();window.pauseComparisonReply=false;document.body.append(panel)')
    page.wait_for_function('n=>comparisonRequests.length>n',arg=before,timeout=7000)
    page.wait_for_function('panel.comparisonPending===null')
    assert page.locator('[data-comparison-line="actual"]').count()>0
    page.evaluate('window.pauseComparisonReply=true')
    page.locator('[data-comparison-days="1"]').click()
    before=page.evaluate('comparisonRequests.length')
    page.evaluate("window.pauseComparisonReply=false;window.dispatchEvent(new Event('online'))")
    page.wait_for_function('n=>comparisonRequests.length>n',arg=before,timeout=7000)
    page.wait_for_function('panel.comparisonPending===null')
    assert page.locator('[data-comparison-line="actual"]').count()>0
    page.locator('[data-comparison-days="7"]').click()
    page.locator('nav [data-tab="overview"]').click()
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()


def check_plan_comparison(page):
    assert page.locator('.overview .plan-energy-grid .compact-metric').count()==2
    assert '24,17' in page.locator('.overview .plan-energy').inner_text()
    assert '35,50' in page.locator('.overview .plan-energy').inner_text()
    page.locator('nav [data-tab="model"]').click()
    page.wait_for_function('panel.comparisonPending===null')
    page.wait_for_selector('[data-comparison-line="forecast"]')
    assert page.locator('[data-comparison-days="7"]').get_attribute('aria-pressed')=='true'
    page.wait_for_function('panel.comparisonPending===null')
    assert page.locator('[data-comparison-line="forecast"]').count()>0
    assert page.locator('[data-comparison-line="actual"]').count()>1, 'Unknown sensor readings must break the line'
    for width in (360,390,430,768,1440):
        page.set_viewport_size({'width':width,'height':900})
        for days in (1,7,30):
            previous=page.evaluate('comparisonRequests.length')
            page.locator(f'[data-comparison-days="{days}"]').click()
            page.wait_for_function('n=>comparisonRequests.length>n',arg=previous)
            page.evaluate('()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
            page.wait_for_function('panel.comparisonPending===null')
            assert page.locator(f'[data-comparison-days="{days}"]').get_attribute('aria-pressed')=='true'
            assert page.evaluate('comparisonRequests.at(-1).end-comparisonRequests.at(-1).start')==days*86400
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (width,days)
            box=page.locator('.comparison-plot').bounding_box()
            assert box['x']>=0 and box['x']+box['width']<=width
        if width==390:
            page.locator('[data-comparison-days="7"]').click()
            page.locator('.comparison-card').screenshot(path=str(ARTIFACTS/'heating-frozen-comparison-390.png'))
    page.locator('.comparison-plot').focus();page.locator('.comparison-plot').press('ArrowRight')
    assert 'Очікувана' in page.locator('.comparison-readout').inner_text()
    page.locator('.comparison-dates summary').click()
    page.locator('[data-comparison-date="from"]').fill('2026-10-25')
    page.locator('[data-comparison-date="to"]').fill('2026-10-26')
    page.locator('[data-comparison-apply]').click()
    assert page.evaluate('comparisonRequests.at(-1).end-comparisonRequests.at(-1).start')==49*3600
    assert page.locator('[data-comparison-days][aria-pressed="true"]').count()==0
    page.locator('.comparison-dates summary').click()
    page.evaluate('window.noComparisonForecast=true')
    page.locator('[data-comparison-days="7"]').click()
    page.wait_for_function('panel.comparisonPending===null')
    assert page.locator('[data-comparison-line="forecast"]').count()==0
    assert page.locator('[data-comparison-line="actual"]').count()>0
    assert 'Показано фактичну температуру' in page.locator('.comparison-status').inner_text()
    page.evaluate('window.noComparisonForecast=false;window.emptyComparison=true')
    page.locator('[data-comparison-days="7"]').click()
    page.wait_for_function('panel.comparisonPending===null')
    assert 'Фактичних вимірів' in page.locator('.comparison-status').inner_text()
    assert page.locator('.comparison-plot svg').count()==1
    page.evaluate('window.emptyComparison=false')
    page.locator('[data-comparison-days="7"]').click()
    page.wait_for_function('panel.comparisonPending===null')
    assert page.locator('[data-comparison-line="forecast"]').count()>0
    assert page.evaluate('calls.length===0'), 'History selection cannot control hardware'
    page.locator('nav [data-tab="overview"]').click()
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
    page.set_viewport_size({'width':1440,'height':1100})


def check_compact_overview(page):
    # WebKit can take longer than the real controller heartbeat period.
    page.evaluate("setHeatingScenario({'sensor.heating_heartbeat':{state:new Date().toISOString()}})")
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
    # Interaction checks may have expanded advice; density is the collapsed view.
    if page.locator('.power-advice[open]').count():page.locator('.power-advice>summary').click()
    assert page.locator('.boiler-card').count()==1, 'Boiler metrics must share one card'
    assert page.locator('.heat-sources>.card').count()==2
    assert page.locator('.hero .hero-outside').count()==1
    assert page.locator('.overview>.metrics').count()==0, 'Old standalone metrics must be removed'
    assert page.locator('[data-native="grid"]').count()==0, 'Grid history is no longer displayed'
    headings=page.locator('.heat-sources>.card,.overview>.chart-card,.overview>.plan-card').evaluate_all('els=>els.map(x=>x.querySelector("h2")?.textContent)')
    assert headings==['Прогноз','Котел','Камін'], headings
    assert page.locator('.overview > :first-child.hero').count()==1, 'Current temperature and truthful status must be first'
    order=page.locator('.overview > *').evaluate_all('els=>els.map(el=>el.className)')
    chart=next(i for i,c in enumerate(order) if 'chart-card' in c.split())
    hero=next(i for i,c in enumerate(order) if 'hero' in c.split())
    action=next(i for i,c in enumerate(order) if 'next-action' in c.split())
    assert page.locator('.overview-metrics').count()==0
    assert page.locator('.next-action .plan-card').count()==1
    details=next(i for i,c in enumerate(order) if 'overview-details' in c.split())
    assert hero < action < chart < details, order
    assert page.locator('.overview .plan-details').count()==0, 'Technical plan details belong on AI'
    assert '17,5' in page.locator('.hero-energy').inner_text(), '24-hour energy belongs in the compact summary, not the boiler card'
    assert page.locator('.boiler-card').get_attribute('data-heating')=='false'
    for binary,power,expected in [('on','6000','true'),('off','9000','true'),('off','0','false'),('unavailable','3000','true'),('unavailable','unavailable','unknown')]:
        page.evaluate('''([binary,power])=>setHeatingScenario({
            'binary_sensor.heating_boiler_active':{state:binary},
            'sensor.heating_power_confirmed':{state:power},
            'sensor.heating_controller':{attributes:{proposed_action:'Нагрів · термостат +2 °C'}}
        })''',[binary,power])
        assert page.locator('.boiler-card').get_attribute('data-heating')==expected
        if expected=='true':
            red,green,blue=background_rgb(page.locator('.boiler-card'))
            assert red>green and blue>green, 'Heating boiler must have a red tint'
            assert page.locator('.boiler-card').evaluate("el=>getComputedStyle(el).backgroundImage==='none'"), 'Source highlight should be a calm flat tint'
    accents=[]
    for phase,active in [('Неактивний','off'),('Розпалювання','off'),('Горить','on'),('Інтенсивно горить','on'),('Згасає','on')]:
        page.evaluate('''([phase,active])=>setHeatingScenario({
            'sensor.heating_fireplace':{state:phase,attributes:{temperature:21.8+({'Неактивний':.2,'Розпалювання':3,'Горить':6,'Інтенсивно горить':11,'Згасає':4}[phase]),delta:{'Неактивний':.2,'Розпалювання':3,'Горить':6,'Інтенсивно горить':11,'Згасає':4}[phase]}},
            'binary_sensor.heating_fireplace_active':{state:active},
            'sensor.heating_fan':{attributes:{selected_level:phase==='Інтенсивно горить'?3:2,requested:active==='on',manual_running:active==='off'}},
            'fan.circulation':{state:'on',attributes:{percentage:phase==='Інтенсивно горить'?60:42}}
        })''',[phase,active])
        assert page.locator('.fireplace-card').get_attribute('data-phase')==phase
        assert phase in page.locator('.fireplace-card .fire-state').inner_text()
        assert ('60 %' if phase=='Інтенсивно горить' else '42 %') in page.locator('.fan-actual').inner_text()
        accents.append(page.locator('.fire-phase').evaluate('el=>getComputedStyle(el).color'))
        if phase!='Неактивний':
            red,green,blue=background_rgb(page.locator('.fireplace-card'))
            assert (red>green and blue>green) if phase in ('Горить','Інтенсивно горить') else (red>green>blue), (phase,'wrong tint')
        if page.viewport_size['width']<=430:
            assert page.locator('.heat-sources').bounding_box()['height']<330, (phase,'fireplace too tall')
            assert page.locator('.fan-actual').evaluate('el=>el.scrollWidth<=el.clientWidth')
        if page.viewport_size['width']==360:
            page.locator('.fireplace-card').screenshot(path=str(ARTIFACTS/f'heating-fireplace-{phase}-360.png'))
    assert len(set(accents))>=3, 'Off, burning and transitional phases need distinct accents'
    page.evaluate("setHeatingScenario({'sensor.heating_forecast':{attributes:{schedule_complete:true,weather_complete:true}},'sensor.heating_outage_schedule':{attributes:{known_until:Date.now()/1000+86400}}})")
    assert page.locator('[data-controller-health]:not(.hidden)').count()==0, 'Complete forecast must not show generic warnings'
    assert 'Тло — комфортний діапазон' not in page.locator('.chart-card').inner_text()
    assert 'Час майбутнього горіння невідомий' not in page.locator('.chart-card').inner_text()
    page.locator('.forecast-help summary').click()
    assert 'Час майбутнього горіння невідомий' in page.locator('.forecast-help').inner_text()
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), 'Forecast help overflow'
    page.locator('.forecast-help summary').click()
    for missing in (0,42,59,60):
        page.evaluate('''missing=>setHeatingScenario({'sensor.heating_forecast':{attributes:{
            schedule_complete:true,weather_complete:true,weather_missing_minutes:missing}}})''',missing)
        assert page.locator('[data-controller-health]:not(.hidden)').count()==0, (missing,'Tolerated weather tail must not warn')
    page.evaluate("setHeatingScenario({'sensor.heating_forecast':{attributes:{schedule_complete:false,weather_complete:true}}})")
    assert page.locator('[data-controller-health]:not(.hidden)').count()==0, 'Partial schedule is used without a generic incompleteness notice'
    for missing in (61,95,None):
        page.evaluate('''missing=>setHeatingScenario({'sensor.heating_forecast':{attributes:{
            schedule_complete:true,weather_complete:false,weather_missing_minutes:missing}}})''',missing)
        assert 'Погодинна погода неповна' in page.locator('[data-controller-health]:not(.hidden)').inner_text()
    page.evaluate("""setHeatingScenario({
        'sensor.heating_forecast':{attributes:{schedule_complete:false,weather_complete:true,weather_missing_minutes:42}},
        'sensor.heating_outage_schedule':{attributes:{emergency:true,warning:'Аварійне відключення'}}})""")
    warnings=page.locator('[data-controller-health]:not(.hidden)').all_text_contents()
    assert all('Графік мережі неповний' not in warning for warning in warnings)
    assert any('Аварійне відключення' in warning for warning in warnings)
    assert all('Погодинна погода неповна' not in warning for warning in warnings)
    page.evaluate("""setHeatingScenario({
        'sensor.heating_forecast':{attributes:{schedule_complete:false,weather_complete:true,outage_mode:'normal'}},
        'sensor.heating_outage_schedule':{attributes:{mode:'normal',warning:null,emergency:false,outages:[]}}})""")
    assert page.locator('[data-controller-health]:not(.hidden)').count()==0, 'Normal mode must not warn about absent schedule'
    assert page.locator('[data-forecast-metric="schedule"]').count()==0
    page.evaluate("""setHeatingScenario({'sensor.heating_forecast':{attributes:{schedule_complete:true,weather_complete:true}},
        'sensor.heating_outage_schedule':{attributes:{mode:'normal',assumed_available:true,warning:null,emergency:false}}})""")
    assert page.locator('[data-controller-health]:not(.hidden)').count()==0
    assert page.locator('[data-forecast-metric="schedule"]').count()==0
    page.evaluate("""setHeatingScenario({
        'sensor.heating_forecast':{attributes:{schedule_complete:true,weather_complete:true,outage_mode:'normal'}},
        'sensor.heating_outage_schedule':{attributes:{mode:'unknown',warning:'Графік недоступний'}}})""")
    assert 'Графік недоступний' in page.locator('[data-controller-health]:not(.hidden)').inner_text(), 'Unknown source must remain a warning'
    page.evaluate("""setHeatingScenario({
        'sensor.heating_forecast':{attributes:{schedule_complete:false,weather_complete:true}},
        'sensor.heating_outage_schedule':{attributes:{mode:'scheduled',emergency:true,warning:'Аварійні відключення: графік не гарантує світло'}}})""")
    assert any('Аварійні відключення' in text for text in page.locator('[data-controller-health]:not(.hidden)').all_text_contents())
    page.evaluate("setHeatingScenario({'sensor.heating_forecast':{attributes:{planned_kwh:null}}})")
    assert page.locator('.hero-energy [data-info="sensor.heating_forecast"] strong').inner_text()=='—'
    # Automatic completion is separate from the future plan and manual power.
    page.evaluate("""setHeatingScenario({'sensor.heating_forecast':{attributes:{morning_reserve:{
        planned_minutes:30,confirmed_completed_minutes:0,confirmed_kwh:0,manual_completed_minutes:12,
        reserve_sufficient:null,predicted_sufficient:true}}}})""")
    page.locator('nav [data-tab="model"]').click()
    page.locator('nav [data-tab="settings"]').click()
    page.locator('[data-tech]').click()
    if not page.locator('.history-execution[open]').count():page.locator('.history-execution>summary').click()
    page.locator('.execution-details>summary').click()
    metrics=page.locator('[data-reserve-execution]')
    assert 'Заплановано вранці' in metrics.inner_text()
    assert 'Автоматично виконано' in metrics.inner_text()
    assert 'Ручний нагрів вранці' in metrics.inner_text()
    values=metrics.locator('strong').all_text_contents()
    assert values==['30,0 хв','0,0 хв','0,00 кВт·год','12,0 хв'],values
    assert 'бракує перевірки потрібного горизонту' in page.locator('.plan-card').inner_text()
    page.evaluate("""setHeatingScenario({'sensor.heating_forecast':{attributes:{morning_reserve:{
        reserve_sufficient:false,predicted_sufficient:false,day_deficit_minutes:95,day_max_shortfall:.42,
        impossibility_reason:'Знайдений план має дефіцит; розширений пошук виконаний, фізичну неможливість не доведено'}}}})""")
    text=page.locator('.plan-card').inner_text()
    assert '95 хв' in text and '0,42 °C' in text and 'фізичну неможливість не доведено' in text
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    page.evaluate("setHeatingScenario({'sensor.heating_forecast':{attributes:{morning_reserve:null}}})")
    assert page.locator('[data-reserve-execution]').count()==0
    page.evaluate('panel.hass=mockHass')
    page.locator('nav [data-tab="overview"]').click()
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()


def check_compact_tabs(page):
    page.locator('nav [data-tab="settings"]').click()
    assert page.locator('.settings-page').count()==1
    levels=page.locator('.circulation-levels [data-control]').evaluate_all('els=>els.map(el=>el.dataset.control)')
    assert levels==['fan_night_limit','fan_speed','fan_intense_speed'], levels
    field=page.locator('[data-control="fan_intense_speed"]')
    field.fill('65');field.press('Tab')
    page.wait_for_function('calls.some(c=>c.data.entity_id==="input_number.heating_fan_intense_speed")')
    assert page.evaluate('calls.at(-1).data.value')==65
    page.evaluate('calls=[];panel.hass=mockHass')
    page.locator('nav [data-tab="model"]').click()
    assert page.locator('.report-summary strong').count()==3
    assert page.locator('.model-tools,.history-raw').count()==0
    assert page.locator('[data-learning-details]').get_attribute('open') is None
    page.evaluate("""window.savedWS=mockHass.callWS;window.learningEventsCalls=0;
        mockHass.callWS=async request=>{
            if(request.type!=='heating_ai_legacy/learning_events')return savedWS(request);
            if(request.revision!=='mobile32')throw Error('Wrong revision');
            ++learningEventsCalls;
            return {revision:'mobile32',events:[{at:1797351420,version:32,kind:'applied'}]};
        };
        setHeatingScenario({'sensor.heating_model':{attributes:{active_version:32,learning_summary:{
            revision:'mobile32',applied:{at:1797351420,version:32,kind:'incremental',changes:[
                {parameter:'room_loss',before:.008192,after:.00827392}]},validation:{status:'pending'},
            solar:{stage:'no_candidate',eligible_windows:0,comfort_credit:false}}}}});""")
    assert 'v32 активна' in page.locator('.report-learning').inner_text()
    assert page.evaluate('learningEventsCalls')==0
    learning=page.locator('[data-learning-details]>summary')
    learning.press('Enter')
    page.wait_for_selector('[data-learning-details] li >> text=Застосовано')
    assert page.evaluate('learningEventsCalls')==1
    learning.press('Enter')
    assert page.locator('[data-learning-details]').get_attribute('open') is None
    learning.press('Enter')
    assert page.locator('[data-learning-details] li').is_visible()
    assert page.evaluate('learningEventsCalls')==1
    page.wait_for_selector('[data-show-forecast]')
    page.locator('[data-show-forecast]').click()
    assert page.locator('[data-comparison-line="forecast"]').count()==0
    page.locator('[data-show-forecast]').click()
    assert page.locator('[data-comparison-line="forecast"]').count()>0
    assert page.locator(".model-accuracy .report-points").is_visible()
    original_size = page.viewport_size
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        for width in (320, 360, 390, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.locator(".model-accuracy .report-points").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    page.evaluate("mockHass.callWS=savedWS;panel.hass=mockHass")
    page.emulate_media(color_scheme="light")
    page.set_viewport_size(original_size)
    page.locator('nav [data-tab="settings"]').click()
    page.locator('[data-tech]').click()
    assert page.locator('.history-group[open]').count()==0
    assert page.locator('.history-group').count()==6
    page.locator('.history-power>summary').click()
    assert page.locator('.modulation-details').get_attribute('open') is None
    page.locator('.modulation-details>summary').click()
    assert page.locator('.modulation-details .history-bars').is_visible()
    page.locator('.modulation-details .history-raw>summary').click()
    assert page.locator('.modulation-details tbody tr').count()==3
    page.locator('.modulation-details>summary').click()
    page.evaluate("""setHeatingScenario({'sensor.heating_model':{attributes:{
        parameters:{validated:true,version:4},last_result:'legacy',
        learning_status:'collecting',learning_gate:'qualified_inputs_required',
        independent_windows:0,qualified_minutes:0,active_version:4,
        next_learning:'2026-11-24T10:00:00+02:00',
        learning_attempt:{time:'2026-10-21T20:45:00+03:00',status:'rejected',reason:'Немає поліпшення holdout'}}}})""")
    page.locator('.history-learning>summary').click()
    assert page.locator('.history-learning .history-bars').is_visible()
    assert 'Збирає дані' in page.locator('.learning-progress-head').inner_text()
    assert 'Активна модель v4' in page.locator('.learning-progress-head').inner_text()
    assert 'Очікуємо незалежних придатних вимірювань' in page.locator('.learning-progress-reason').inner_text()
    assert 'Незалежні вікна' in page.locator('.learning-progress-metrics').inner_text()
    assert 'Наступний аналіз' in page.locator('.learning-progress-dates').inner_text()
    assert 'Немає поліпшення holdout' not in page.locator('.learning-progress-head').inner_text()
    page.locator('.learning-legacy summary').click()
    assert 'Немає поліпшення holdout' in page.locator('.learning-legacy').inner_text()
    page.evaluate("""setHeatingScenario({'sensor.heating_model':{attributes:{
        learning_status:'accepted',learning_gate:'independent_holdout_passed',
        active_version:5,independent_windows:12,qualified_minutes:480,
        candidate_holdout_mae_1h:0.125,candidate_holdout_mae_3h:0.325}}})""")
    assert 'Коефіцієнти оновлено' in page.locator('.learning-progress-head').inner_text()
    assert 'MAE 3 год' in page.locator('.learning-progress-metrics').inner_text()
    page.evaluate('panel.hass=mockHass')
    page.locator('.history-system>summary').click()
    assert page.locator('.model-advanced details').get_attribute('open') is None
    page.locator('.model-advanced summary').click()
    assert page.locator('.parameter-grid').is_visible()
    assert page.locator('.controller-facts').is_visible()
    page.evaluate("""setHeatingScenario({'sensor.heating_model':{attributes:{forecast_validation:{
        groups:[{kind:'measured_inputs',horizon:'required',minimum_hours:39,maximum_hours:39,
            count:10,days:8,mae:0.2,age_hours:2}],rejected:{measurement_gap:3}}}}})""")
    assert 'Потрібний' in page.locator('.model-advanced .validation-table').inner_text()
    assert '10 / 8' in page.locator('.model-advanced .validation-table').inner_text()
    assert 'Прогалина — 3' in page.locator('.model-advanced').inner_text()
    page.evaluate("""setHeatingScenario({'sensor.heating_controller_quality':{attributes:{
        accuracy_periods:{as_of:1795708800,groups:[{horizon:6,model_version:6,equipment_version:2,physical_mode:'fixed_6',
            basis:'sensor_report',weather_known:true,schedule_known:false,periods:{
              7:{count:2,days:1,missing_days:6,mae:0.125,bias:-0.125},
              14:{count:4,days:3,missing_days:11,mae:0.25,bias:0},
              30:{count:8,days:5,missing_days:25,mae:0.375,bias:0.2}}}]},
        advisory_validation:{groups:[{horizon:48,basis:'conditional_repeat',weather_known:false,schedule_known:false,
            independent:{n:2,mae:0.65,bias:-0.25},all_reports:{n:16},days:3}],pending:{48:3}}}}})""")
    page.locator('.history-accuracy>summary').click()
    page.locator('.accuracy-periods summary').click()
    assert '0,125' in page.locator('.accuracy-periods').inner_text()
    assert '6 без даних' in page.locator('.accuracy-periods').inner_text()
    assert '0,375' in page.locator('.accuracy-periods').inner_text()
    page.locator('.advisory-accuracy summary').click()
    assert 'Умовний повтор нагріву' in page.locator('.advisory-accuracy').inner_text()
    assert '0,650' in page.locator('.advisory-accuracy').inner_text()
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    page.locator('.model-advanced summary').click()
    page.locator('nav [data-tab="overview"]').click()
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
    page.evaluate("""setHeatingScenario({'sensor.heating_forecast':{attributes:{cycle_energy:{
        observed_kwh:12.3,remaining_kwh:4.2,projected_total_kwh:16.5,observation_complete:true,
        baseline:{kwh:17,at:Date.now()/1000},change_sources:['weather']},stress_scenarios:[
        {name:'cold_low_solar',deficit_degree_hours:0.4,hypothetical:true}]}}})""")
    page.locator('nav [data-tab="model"]').click()
    page.locator('nav [data-tab="settings"]').click()
    page.locator('[data-tech]').click()
    if not page.locator('.history-execution[open]').count():page.locator('.history-execution>summary').click()
    page.locator('.execution-details>summary').click()
    assert '16,50' in page.locator('[data-cycle-budget]').inner_text()
    page.locator('.plan-details summary').click()
    assert 'погода' in page.locator('.plan-details').inner_text()
    assert 'Гіпотетичні' in page.locator('.plan-details').inner_text()
    page.evaluate("""setHeatingScenario({'sensor.heating_forecast':{attributes:{cycle_energy:{
        observed_kwh:12.3,remaining_kwh:4.2,projected_total_kwh:null,observation_complete:false}}}})""")
    assert 'часткові дані' in page.locator('[data-cycle-budget]').inner_text()
    assert '= —' in page.locator('[data-cycle-budget]').inner_text()
    page.evaluate('panel.hass=mockHass')
    if page.locator('.execution-details[open]').count():page.locator('.execution-details>summary').click()
    page.locator('nav [data-tab="overview"]').click()
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()


def check_system_settings(page):
    page.locator('nav [data-tab="settings"]').click()
    panel=page.locator('.system-settings')
    assert panel.get_attribute('open') is None
    panel.locator(':scope>summary').click()
    assert page.evaluate('systemRequests.length')==0
    fields=page.locator('[data-system-key]')
    assert fields.count()==45, fields.count()
    for key in ('kws_reset_delay','kws_auto_restore','voltage_thermostat_protection','voltage_thermostat_restore','day_insurance','day_insurance_start','day_insurance_end',
                'day_insurance_kwh','day_insurance_deficit'):
        assert page.locator(f'[data-system-key="{key}"]').count()==1, key
    for summary in panel.locator('.system-group>summary').all():summary.click()
    assert panel.locator('.system-help').count()==76
    for key in ('day_insurance','day_insurance_start','day_insurance_end','day_insurance_kwh','day_insurance_deficit'):
        assert panel.locator(f'[data-system-help="{key}"]').count()==1, key
    assert page.locator('[data-system-key="day_insurance"]').input_value()=='disabled'
    assert page.locator('[data-system-key="kws_reset_delay"]').input_value()=='120'
    assert panel.locator('[data-system-help="kws_reset_delay"]').count()==1
    page.locator('[data-system-help="fire_start_delta"]').click()
    assert page.locator('.system-dialog').is_visible()
    assert '5' in page.locator('.system-dialog').inner_text()
    page.keyboard.press('Escape')
    page.locator('.system-dialog').wait_for(state='detached')
    assert page.locator('.system-dialog').count()==0
    assert page.evaluate('systemRequests.length')==0, 'Reading settings/help must not write'
    help_keys=panel.locator('[data-system-help]').evaluate_all('els=>els.map(el=>el.dataset.systemHelp)')
    for key in help_keys:
        page.evaluate("key=>[...panel.shadowRoot.querySelectorAll('[data-system-help]')].find(el=>el.dataset.systemHelp===key).click()",key)
        assert page.locator('.system-dialog h2').inner_text().strip()
        assert 'undefined' not in page.locator('.system-dialog').inner_text()
        page.locator('[data-system-close]').click()
    assert page.evaluate('systemRequests.length')==0
    before=page.evaluate("panel.hass.states['sensor.heating_system_settings'].attributes.values.outage_max_age")
    field=page.locator('[data-system-key="outage_max_age"]')
    field.fill('7200');field.press('Tab')
    assert page.evaluate('systemRequests.length')==0, 'Editing a draft must not apply it'
    assert page.evaluate("panel.hass.states['sensor.heating_system_settings'].attributes.values.outage_max_age")==before
    page.locator('[data-system-save]').last.click()
    page.wait_for_function('systemRequests.length===1')
    assert page.evaluate('systemRequests[0].path')=='events/heating_system_settings'
    assert page.evaluate('systemRequests[0].data.values')=={'outage_max_age':7200}
    page.wait_for_function("document.querySelector('heating-ai-panel').shadowRoot.querySelector('.system-message').textContent.includes('Зміни збережено')")
    page.evaluate('failSystem=true')
    field.fill('3600');field.press('Tab');page.locator('[data-system-save]').last.click()
    assert 'Не вдалося' in page.locator('.system-message').inner_text()
    page.evaluate('failSystem=false')
    page.locator('[data-system-reset]').click()
    assert field.input_value()=='7200'
    # Both controls are separate, explicit draft settings; confirms the real
    # rendered selects, save payload and persisted values at the UI boundary.
    protection=page.locator('[data-system-key="voltage_thermostat_protection"]')
    restore=page.locator('[data-system-key="voltage_thermostat_restore"]')
    assert protection.input_value()=='enabled' and restore.input_value()=='disabled'
    count=page.evaluate('systemRequests.length')
    protection.select_option('disabled')
    restore.select_option('enabled')
    assert page.evaluate('systemRequests.length')==count
    page.locator('[data-system-save]').last.click()
    page.wait_for_function('n=>systemRequests.length===n',arg=count+1)
    assert page.evaluate('systemRequests.at(-1).data.values')=={
        'voltage_thermostat_protection':'disabled','voltage_thermostat_restore':'enabled'}
    assert page.evaluate("panel.hass.states['sensor.heating_system_settings'].attributes.values.voltage_thermostat_restore")=='enabled'
    protection.select_option('enabled')
    restore.select_option('disabled')
    page.locator('[data-system-save]').last.click()
    page.wait_for_function('n=>systemRequests.length===n',arg=count+2)
    for width in (430,390,360,320):
        page.set_viewport_size({'width':width,'height':850})
        # WebKit commits container queries after the viewport call returns.
        page.evaluate('()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), (width,page.evaluate('({document:document.documentElement.scrollWidth,viewport:innerWidth,body:document.body.getBoundingClientRect().width})'),page.locator('heating-ai-panel').evaluate("el=>[...el.shadowRoot.querySelectorAll('*')].filter(x=>x.getBoundingClientRect().right>innerWidth||x.scrollWidth>x.clientWidth+1).map(x=>[x.tagName,x.className,x.getBoundingClientRect().width,x.scrollWidth,x.clientWidth,(x.textContent||'').slice(0,70)])"))
        for control in page.locator('[data-system-key],.system-help').all():
            assert control.bounding_box()['height']>=44
        page.locator('[data-system-help="floor_air"]').click()
        box=page.locator('.system-dialog').bounding_box()
        assert box['x']>=0 and box['x']+box['width']<=width
        if width==390:page.locator('.system-dialog').screenshot(path=str(ARTIFACTS/'heating-system-help-390.png'))
        page.locator('[data-system-close]').click()
        if width==390:panel.screenshot(path=str(ARTIFACTS/'heating-system-settings-390.png'))
    # Close nested groups so the main density checks still inspect the default layout.
    for summary in panel.locator('.system-group>summary').all():summary.click()
    panel.locator(':scope>summary').click()
    page.set_viewport_size({'width':1440,'height':1100})
    page.evaluate('systemRequests=[];calls=[]')
    page.locator('nav [data-tab="overview"]').click()
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()


def check_equipment(page):
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
    page.set_viewport_size({'width':360,'height':800})
    for mode in ('fixed_3','fixed_6','fixed_9','auto','unconfirmed'):
        page.evaluate("""mode=>setHeatingScenario({
            'sensor.heating_power_model':{state:mode,attributes:{mode_contradiction:false,
                recommendation:{mode:'fixed_6',reason:'Перевірте фізичний режим перед ранковим сеансом',change_before:Date.now()/1000+3600,
                    alternatives:[{nominal_kw:3,feasible:false,deficit_degree_hours:.5},{nominal_kw:6,feasible:true}]}}},
            'sensor.heating_power_confirmed':{state:'1800',attributes:{timestamp:new Date().toISOString(),power_quality:'measured'}}})""",mode)
        assert '1,8' in page.locator('.source-reading').inner_text()
        if page.locator('.power-advice').get_attribute('open') is None:page.locator('.power-advice>summary').click()
        assert 'Ручна зміна' in page.locator('.power-advice').inner_text()
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    page.evaluate("""setHeatingScenario({'sensor.heating_power_confirmed':{state:'unknown',attributes:{confirmation_pending:true,timestamp:new Date().toISOString()}}})""")
    assert page.locator('.source-reading').inner_text().strip()=='—'
    page.evaluate('panel.hass=mockHass')
    page.evaluate("""setHeatingScenario({'sensor.heating_power_model':{state:'auto',attributes:{recommendation:{
        status:'model_bound_insufficient',reason:'Жоден режим не забезпечує весь комфорт',alternatives:[
        {mode:'fixed_3',nominal_kw:3,found:'true',feasible:'false',deficit_degree_hours:4},
        {mode:'fixed_9',nominal_kw:9,found:'true',feasible:'false',deficit_degree_hours:2}]}}}})""")
    assert page.locator('.hero-power').count()==0
    assert '9 кВт' in page.locator('.source-modes').inner_text()
    assert 'Для зменшення дефіциту' in page.locator('.power-advice').inner_text()
    assert page.locator('.hero').bounding_box()['height']<340, page.locator('.hero').bounding_box()
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    page.screenshot(path=str(ARTIFACTS/'heating-recommendation-360.png'),full_page=True)
    page.evaluate('panel.hass=mockHass')
    page.locator('nav [data-tab="settings"]').click()
    headings=page.locator('.settings-grid>.card h2').all_text_contents()
    assert headings==['Керування опаленням','Комфорт','Джерела даних','Години нагріву','Циркуляція','Котел'],headings
    page.locator('.additional-settings>summary').click()
    assert page.locator('[data-system-key="floor_air"]').evaluate('el=>el.validity.stepMismatch')
    page.evaluate("mockHass.states={...mockHass.states,'switch.recuperator':{state:'on',attributes:{friendly_name:'Рекуператор вітальні'}},'fan.bath':{state:'unavailable',attributes:{friendly_name:'Витяжка ванної'}}};panel.hass={...mockHass}")
    assert not page.locator('[data-system-key="recuperator_entity"],[data-system-key="bath_entity"]').count()
    page.locator('[data-system-key="boiler_power_mode"]').select_option('auto')
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'), 'Long AUTO selection must fit a narrow settings column'
    page.locator('[data-system-key="boiler_power_mode"]').select_option('fixed_6')
    assert not page.evaluate('systemRequests.length')
    page.locator('[data-system-save]').first.click()
    page.wait_for_function('systemRequests.length===1')
    assert page.evaluate('systemRequests[0].data.values')=={'boiler_power_mode':'fixed_6'}
    assert not page.evaluate('calls.length'), 'Describing equipment must not command a device'
    page.wait_for_function("!document.querySelector('heating-ai-panel').shadowRoot.querySelector('[data-system-key=boiler_power_mode]').disabled")
    page.evaluate('systemRequests=[];panel.hass=mockHass')
    page.locator('nav [data-tab="overview"]').click()
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
    if page.locator('.power-advice[open]').count():page.locator('.power-advice>summary').click()
    page.set_viewport_size({'width':1440,'height':1100})


def check_controller_incident(page):
    if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
    page.set_viewport_size({'width':360,'height':800})
    page.evaluate("""setHeatingScenario({
        'sensor.heating_controller':{state:'Тимчасовий auto',attributes:{control_method:'temporary_native_auto',reason:'Помилка циклу: null record'}},
        'sensor.heating_diagnostics':{attributes:{control_health:'fallback'}}})""")
    assert 'null record' in page.locator('[data-controller-health]').inner_text()
    assert 'бракує актуальних' not in page.locator('[data-controller-health]').inner_text()
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    page.evaluate("""setHeatingScenario({'sensor.heating_power_confirmed':{state:'0',attributes:{timestamp:new Date(Date.now()-600000).toISOString()}}})""")
    assert page.locator('.boiler-status').inner_text()=='Немає даних', page.locator('.boiler-status').inner_text()
    assert page.locator('.source-reading').inner_text().strip()=='—'
    page.evaluate("""setHeatingScenario({'sensor.heating_power_confirmed':{state:'0',attributes:{timestamp:new Date().toISOString()}}})""")
    assert page.locator('.boiler-status').inner_text()=='Очікування'
    assert '0,0' in page.locator('.source-reading').inner_text().strip()
    page.evaluate('panel.hass={...mockHass}')
    page.set_viewport_size({'width':1440,'height':1100})


def main(engine='chromium'):
    ARTIFACTS.mkdir(exist_ok=True)
    server=ThreadingHTTPServer(('127.0.0.1',0),partial(QuietHandler,directory=str(ROOT)))
    Thread(target=server.serve_forever,daemon=True).start()
    try:
        with sync_playwright() as p:
            executable={'executable_path':'/usr/bin/chromium'} if engine=='chromium' and Path('/usr/bin/chromium').exists() else {}
            browser=getattr(p,engine).launch(**executable,**({'args':['--no-sandbox']} if engine=='chromium' else {}))
            page=browser.new_page(viewport={'width':1440,'height':1100},device_scale_factor=1)
            errors=[]
            page.on('pageerror',lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{server.server_port}/tests/browser-fixture.html')
            page.wait_for_selector('heating-ai-panel .hero-status h1')
            page.evaluate('''fields=>{
                mockHass.states={...mockHass.states,'sensor.heating_system_settings':{state:'Налаштування системи',attributes:{revision:0,persisted_revision:0,schema_version:1,values:Object.fromEntries(fields.map(f=>[f.key,f.value]))}}};
                panel.hass={...mockHass};
            }''',system_fields({},dict(DEFAULT_MODEL,floor_air=.02839661755318365)))
            check_comparison_delivery(page)
            check_plan_comparison(page)
            check_compact_overview(page)
            check_controller_incident(page)
            page.wait_for_function('nativeConfigs.length === 2')
            check_compact_tabs(page)
            check_equipment(page)
            check_system_settings(page)
            page.wait_for_selector('.history-plot svg')
            check_theme_and_motion(page)
            assert page.locator('[data-history-lane="boiler"][data-state="on"]').count()==2, 'Past boiler runs must remain visible when the binary sensor is new'
            assert '4 год 0 хв' in page.locator('.history-totals').inner_text()
            assert page.evaluate("historyRequests[0].entity_ids.includes('sensor.heating_boiler_stage')")
            assert page.evaluate("!historyRequests[0].entity_ids.includes('sensor.heating_power_confirmed')"), 'Do not load the high-frequency raw power stream'
            page.locator('[data-history-range="6"]').click()
            page.locator('[data-history-series="outside"]').click()
            assert page.locator('[data-history-line="outside"]').count()>0
            page.locator('.history-plot').focus();page.locator('.history-plot').press('ArrowLeft')
            page.wait_for_selector('.history-crosshair',state='attached')
            assert 'Котел:' in page.locator('.history-card .history-readout').inner_text() and 'Камін:' in page.locator('.history-card .history-readout').inner_text()
            page.locator('[data-history-range="24"]').click()
            assert page.locator('.forecast-plot [data-forecast-lane="fireplace"]').count()>0
            assert page.locator('.chart-card .legend').count()==0
            assert page.locator('.fireplace-card').count()==1, 'Fireplace must have a visible overview card'
            assert page.locator('.fireplace-card').bounding_box()['y']>=page.locator('.chart-card').bounding_box()['y']+page.locator('.chart-card').bounding_box()['height'], 'Source tiles follow the forecast; full plan is on demand'
            page.evaluate('''() => {
                const updated={...mockHass.states,
                  'sensor.heating_fireplace':{state:'Горить',attributes:{temperature:25.6,delta:4.1,trend:1.2}},
                  'binary_sensor.heating_fireplace_active':{state:'on',attributes:{}},
                  'sensor.heating_fan':{state:'Очікування живлення',attributes:{requested:'true',control_enabled:'true',proposed_percentage:42,reason:'Запит є; резервне живлення вентилятора не підтверджено'}}};
                panel.hass={...mockHass,states:updated};
            }''')
            fire=page.locator('.fireplace-card')
            assert '25,6' in fire.inner_text()
            assert not fire.locator('details').get_attribute('open'), 'Technical details should stay collapsed'
            fire.locator('summary').click()
            assert '+4,1' in fire.inner_text()
            assert 'резервне живлення' in fire.inner_text()
            assert 'Вимкнено' in fire.inner_text(), 'Pending fan demand must not be presented as actual airflow'
            page.evaluate("panel.hass={...panel.hass,states:{...panel.hass.states,'sensor.heating_fireplace':{state:'Датчик недоступний',attributes:{temperature:25.6,delta:4.1,trend:1.2}}}}")
            assert fire.locator('details').get_attribute('open') is not None, 'Live readings must preserve expanded details'
            assert '25,6' not in fire.inner_text() and 'Датчик недоступний' in fire.inner_text(), 'Unavailable fireplace must not show stale heat readings'
            page.locator('[data-settings-target="fireplace-settings"]').click()
            assert page.locator('#fireplace-settings [data-control="fan_mode"]').is_visible()
            page.locator('nav [data-tab="overview"]').click()
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            page.evaluate('panel.hass=mockHass')
            page.locator('[data-press="weather_refresh"]').click()
            page.wait_for_function('calls.length === 1')
            assert page.evaluate('calls[0]')=={'domain':'input_button','service':'press','data':{'entity_id':'input_button.heating_forecast_refresh'}}
            page.evaluate('calls=[]')
            # All 25 controls from the original climate dashboards remain reachable.
            expected_controls={
                'ai_auto_apply','armed','fan_control','restore_once','weather_refresh','rollback',
                'end','sleep_end','sleep_start','start','fan_night_limit','fan_speed','fan_intense_speed','lower',
                'monthly_budget','native_setpoint','night_lower','night_target','night_upper',
                'session_limit','target','upper','fan_mode','mode','strategy',
            }
            reachable=set()
            for tab in ('overview','settings','model'):
                page.locator(f'nav [data-tab="{tab}"]').click()
                if tab=='overview' and not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
                reachable.update(page.locator('[data-control],[data-press]').evaluate_all('els=>els.map(el=>el.dataset.control || el.dataset.press)'))
                if tab=='settings':
                    page.locator('[data-tech]').click()
                    reachable.update(page.locator('[data-control],[data-press]').evaluate_all('els=>els.map(el=>el.dataset.control || el.dataset.press)'))
            assert expected_controls<=reachable, ('Missing original controls',expected_controls-reachable)
            page.locator('nav [data-tab="overview"]').click()
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            # A live measurement must not tear down native HA chart subscriptions.
            page.wait_for_function('panel.nativeCards.size === 2')
            page.evaluate('''() => {
                window.chartDisconnects=0;
                window.firstHistory=panel.nativeCards.get('energy');
                window.historyFetchesBeforeUpdate=historyRequests.length;
                const observer=new MutationObserver(records=>{
                    for(const record of records) for(const node of record.removedNodes)
                        if(node===firstHistory || node.contains?.(firstHistory)) chartDisconnects++;
                });
                observer.observe(panel.shadowRoot,{childList:true,subtree:true});
                panel.hass={...mockHass,states:{...mockHass.states,
                    'sensor.heating_heartbeat':{...mockHass.states['sensor.heating_heartbeat'],state:new Date().toISOString()}}};
            }''')
            page.wait_for_timeout(100)
            assert page.evaluate('chartDisconnects === 0'), 'Live update disconnected native charts'
            assert page.evaluate('historyFetchesBeforeUpdate === historyRequests.length'), 'Ordinary live updates must reuse Recorder history'
            # HA sidebar/card width can change without a viewport resize.
            page.evaluate("panel.style.width='720px'")
            page.wait_for_timeout(150)
            assert len(page.locator('.columns').evaluate('el=>getComputedStyle(el).gridTemplateColumns.split(" ")'))==1, 'Layout uses viewport instead of panel width'
            page.evaluate("panel.style.removeProperty('width')")
            page.screenshot(path=str(ARTIFACTS/'heating-desktop.png'),full_page=True)
            for width in (1920,1440,1024,768,620,600,430,390,360,320):
                # The expanded calendar checks can outlast a real heartbeat.
                # Keep the live fixture alive; incident checks exercise staleness separately.
                page.evaluate("mockHass.states={...mockHass.states,'sensor.heating_heartbeat':{...mockHass.states['sensor.heating_heartbeat'],state:new Date().toISOString()}};panel.hass={...mockHass}")
                page.set_viewport_size({'width':width,'height':1000})
                for tab in ('overview','settings','model'):
                    page.locator(f'nav [data-tab="{tab}"]').click()
                    if tab=='overview' and not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width,tab)
                    assert page.evaluate('''()=>{const ids=[...panel.shadowRoot.querySelectorAll('[id]')].map(el=>el.id);return ids.length===new Set(ids).size}'''), (width,tab,'duplicate IDs')
                    if tab in ('settings','model'):
                        for control in page.locator('.field input:visible,.field select:visible,.field button:visible').all():
                            assert control.bounding_box()['height']>=44, (width,tab,'small touch target')
                        if width in (360,390,430,768):
                            assert page.locator('main').bounding_box()['height']<(2200 if tab=='settings' else 2700), (width,tab,'page not compact',page.locator('main').bounding_box()['height'])
                    if tab=='overview':
                        if width in (360,430):check_compact_overview(page)
                        wait_for_chart_layout(page)
                        svg=page.locator('.forecast-plot svg')
                        assert 240<=svg.bounding_box()['height']<=280, (width,'chart too short')
                        font=svg.locator('text').first.evaluate('el=>parseFloat(el.getAttribute("font-size"))*el.getScreenCTM().a')
                        assert font>=10.5, (width,'unreadable chart labels',font)
                        for canvas in page.locator('fixture-native-chart canvas').all():
                            assert canvas.bounding_box()['width']<=page.locator('main').bounding_box()['width'], (width,'native canvas overflow')
                        labels=svg.locator('text').evaluate_all('els=>els.map(el=>{const r=el.getBoundingClientRect();return {x:r.x,right:r.right}})')
                        bounds=svg.bounding_box()
                        assert all(r['x']>=bounds['x']-1 and r['right']<=bounds['x']+bounds['width']+1 for r in labels), (width,'clipped chart labels')
                        history=page.locator('.history-plot svg')
                        page.wait_for_function("Math.abs(panel.shadowRoot.querySelector('.history-plot svg').getBoundingClientRect().width-panel.shadowRoot.querySelector('.history-plot svg').viewBox.baseVal.width)<=1")
                        assert 215<=history.bounding_box()['height']<=235, (width,'history too short')
                        assert history.locator('text').first.evaluate('el=>parseFloat(el.getAttribute("font-size"))*el.getScreenCTM().a')>=10.5, (width,'unreadable history labels')
                        assert page.locator('[data-history-lane="boiler"][data-state="on"]').count()==2
                        assert page.locator('.forecast-stats').count()==0
                        assert page.locator('.hero-energy .compact-metric').count()==2
                        for metric in page.locator('.source-reading,.hero-energy .compact-metric').all():
                            assert metric.evaluate('el=>el.scrollWidth<=el.clientWidth'), (width,'metric overflow')
                        forecast_box=page.locator('.chart-card').bounding_box()
                        hero_box=page.locator('.hero').bounding_box()
                        action_box=page.locator('.next-action').bounding_box()
                        assert hero_box['y']+hero_box['height']<=action_box['y']+1
                        assert action_box['y']+action_box['height']<=forecast_box['y']+1
                        assert not page.locator('.next-action').get_attribute('open'), 'Full plan should be on demand'
                        if width in (360,390,430):
                            # Measure the default status-first view, not the optional
                            # expanded Recorder/weather details used by chart tests.
                            if page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
                            assert page.locator('main').bounding_box()['height']<2700, (width,'collapsed overview did not stay compact',page.locator('main').bounding_box())
                            assert page.locator('.hero').bounding_box()['height']<340
                            assert page.locator('.boiler-card').bounding_box()['height']<330, (width,page.locator('.boiler-card').bounding_box(),page.locator('.power-advice').get_attribute('open'))
                            assert page.locator('.heat-sources').bounding_box()['height']<330
                            assert not page.locator('.next-action .plan-card').is_visible()
                        if width<=600:
                            assert page.locator('.heat-sources').bounding_box()['height']<330, (width,'fireplace overview should be compact')
                            left=page.locator('.hero>div').first.bounding_box()
                            right=page.locator('.hero-status').bounding_box()
                            if width<=430:
                                assert abs(right['y']-left['y'])<=3, (width,'temperature and status must share the available width')
                            else:
                                assert right['x']>=left['x']+left['width'], (width,'controller decision should share the comfort row')
                            assert page.locator('.temperature').evaluate('el=>el.scrollWidth <= el.clientWidth'), (width,'temperature overflow')
                        if width>=1024:
                            assert page.locator('.boiler-card').bounding_box()['height']<360, (width,'boiler card should fit its content')
                            assert page.locator('.fireplace-card').bounding_box()['height']<360, (width,'fireplace card should fit its content')
                        if width==390:
                            page.screenshot(path=str(ARTIFACTS/f'heating-mobile-overview-{engine}.png'),full_page=True)
                            page.locator('.overview-details>summary').click()
                            page.locator('.history-card').screenshot(path=str(ARTIFACTS/f'heating-history-mobile-{engine}.png'))
                if width==390:
                    page.screenshot(path=str(ARTIFACTS/'heating-mobile-model.png'),full_page=True)
            page.locator('nav [data-tab="settings"]').click()
            field=page.locator('[data-control="target"]')
            field.fill('22.5')
            page.evaluate("panel.hass={...panel.hass,states:{...panel.hass.states,'sensor.heating_heartbeat':{state:new Date().toISOString(),attributes:{}}}}")
            assert field.input_value()=='22.5', 'Live update overwrote an edited value'
            field.press('Tab')
            page.wait_for_function('window.calls.length === 1')
            assert page.evaluate('calls[0]')=={'domain':'input_number','service':'set_value','data':{'value':22.5,'entity_id':'input_number.heating_target'}}
            page.evaluate('window.failService=true')
            page.locator('[data-control="target"]').fill('23')
            page.locator('[data-control="target"]').press('Tab')
            page.wait_for_selector('[role="alert"]:visible')
            assert 'Немає доступу' in page.locator('[role="alert"]').inner_text()
            page.evaluate("panel.hass={...mockHass,states:{...mockHass.states,'input_number.heating_target':{state:'unavailable',attributes:{}}}}")
            assert page.locator('[data-control="target"]').is_disabled()
            page.evaluate("mockHass.states['sensor.heating_controller'].attributes.reason='<img src=x onerror=alert(1)>'; panel.hass=mockHass")
            page.locator('nav [data-tab="overview"]').click()
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            assert page.locator('heating-ai-panel img').count()==0
            page.evaluate('emptyHistory=true');page.locator('[data-history-refresh]').click()
            page.wait_for_selector('[data-history-lane="boiler"][data-state="unknown"]')
            assert 'немає даних' in page.locator('.history-totals').inner_text()
            page.evaluate('emptyHistory=false;failHistory=true;panel.historyData=null;panel.loadHistory(true)')
            page.wait_for_selector('.history-placeholder >> text=Не вдалося завантажити історію')
            assert page.locator('[data-history-lane="boiler"][data-state="on"]').count()==0
            page.evaluate('failHistory=false');page.locator('[data-history-refresh]').click()
            page.wait_for_selector('[data-history-lane="boiler"][data-state="on"]')
            # Closing the HA view during a request must not suppress the next load.
            page.evaluate('''() => {
                panel.hass={...mockHass,callWS:()=>new Promise(resolve=>window.resolveOldHistory=resolve)};
                panel.historyData=null;panel.loadHistory(true);
                panel.remove();panel.hass=mockHass;
                document.body.append(panel);
            }''')
            page.wait_for_selector('[data-history-lane="boiler"][data-state="on"]',timeout=5000)
            page.evaluate('resolveOldHistory({})')
            page.wait_for_timeout(50)
            assert page.locator('[data-history-lane="boiler"][data-state="on"]').count()==2, 'Late history response replaced a fresh load'
            page.evaluate("panel.hass={...mockHass,themes:{darkMode:false}};document.body.style.background='#fafafa';document.body.style.setProperty('--primary-text-color','#17271f');document.body.style.setProperty('--secondary-text-color','#56675d');document.body.style.setProperty('--ha-card-background','#fff')")
            page.locator('.history-card').screenshot(path=str(ARTIFACTS/f'heating-history-light-{engine}.png'))
            page.locator('.heat-sources').screenshot(path=str(ARTIFACTS/f'heating-sources-light-{engine}.png'))
            page.locator('nav [data-tab="model"]').click()
            page.evaluate("setHeatingScenario({'sensor.heating_ai_summary':{state:'Звіт зі старого джерела'}})")
            page.locator('nav [data-tab="settings"]').click()
            page.locator('[data-tech]').click()
            diagnostics=page.locator('.model-page .diagnostics-card')
            diagnostics.wait_for(state='attached')
            assert diagnostics.locator('h2').text_content()=='Стан системи'
            assert 'Звіт зі старого джерела' not in page.locator('.model-page').inner_text()
            page.locator('nav [data-tab="overview"]').click()
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            page.evaluate('panel.hass={...mockHass,states:{}}')
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            assert page.locator('.boiler-card').get_attribute('data-heating')=='unknown'
            assert page.locator('.hero-energy [data-info="sensor.heating_forecast"] strong').inner_text()=='—'
            assert page.locator('.boiler-status').inner_text()=='Немає даних', page.locator('.boiler-status').inner_text()
            page.evaluate("setHeatingScenario({'sensor.heating_heartbeat':{state:new Date().toISOString()},'sensor.heating_controller':{attributes:{quality:true,control_power_basis:'partial_meter_reserve'}},'sensor.heating_power_confirmed':{state:'unavailable',attributes:{timestamp:new Date().toISOString(),assumed_control_w:6000,control_reserve:{valid:true,upper_w:6200}}},'binary_sensor.heating_boiler_active':{state:'unavailable'}})")
            assert 'Резервний облік' in page.locator('[data-controller-health]').inner_text()
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            if not page.locator('.power-advice[open]').count():page.locator('.power-advice>summary').click()
            page.wait_for_selector('.boiler-card >> text=Для розрахунку:')
            assert 'Для розрахунку: 6,0' in page.locator('.boiler-card').inner_text()
            assert page.locator('.boiler-card').get_attribute('data-heating')=='unknown'
            for width in (320,390,1440):
                page.set_viewport_size({'width':width,'height':900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.evaluate("""setHeatingScenario({
                'sensor.heating_controller':{attributes:{control_power_basis:'fallback_inlet_stage'}},
                'sensor.heating_power_confirmed':{state:'6000',attributes:{timestamp:new Date().toISOString(),measurement_basis:'nominal_inlet_stage',assumed_control_w:null}},
                'binary_sensor.heating_boiler_active':{state:'on'},
                'sensor.heating_plan_history':{attributes:{energy_cycles:[{start:Date.now()/1000-3600,end:Date.now()/1000+3600,observed_kwh:1,calculated_kwh:2,complete:false,initial_plan:{kwh:4}}]}}
            })""")
            page.evaluate("panel.hass={...panel.hass,themes:{darkMode:false}}")
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            page.wait_for_function("document.querySelector('heating-ai-panel').shadowRoot.querySelector('.boiler-status').textContent.includes('розрахунок')")
            assert 'Облік · розрахунок' in page.locator('.plan-energy').inner_text()
            for width in (320,390,1440):
                page.set_viewport_size({'width':width,'height':900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.locator('.boiler-card').screenshot(path=str(ARTIFACTS/f'heating-inlet-{width}-{engine}.png'))
            page.evaluate("""setHeatingScenario({
                'sensor.heating_forecast':{attributes:{plan_id:'long-fixture',created_at:new Date().toISOString()}},
                'sensor.heating_forecast_outlook':{state:'Прогноз температури',attributes:{plan_id:'long-fixture',created_at:new Date().toISOString(),horizon_hours:36,
                    curve:Array.from({length:72},(_,i)=>[Date.now()/1000+(i+1)*1800,21.2,20.5,22,21]),heat_segments:[]}}
            })""")
            page.locator('[data-forecast-horizon="extended"]').click()
            assert '36,0 годин' in page.locator('.forecast-plot svg').get_attribute('aria-label')
            for width in (320,390,1440):
                page.set_viewport_size({'width':width,'height':900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.locator('[data-forecast-horizon="24"]').click()
            assert page.locator('.chart-card h2').inner_text()=='Прогноз'
            assert page.locator('[data-forecast-horizon="24"]').get_attribute('aria-pressed')=='true'
            for grid in ('off','unknown'):
                page.evaluate("""grid=>setHeatingScenario({
                    'sensor.heating_grid':{attributes:{raw:grid}},
                    'sensor.heating_controller':{attributes:{quality:false,control_method:'heat_offset_v2'}},
                    'sensor.heating_diagnostics':{attributes:{control_health:'healthy'}},
                    'sensor.heating_power_confirmed':{state:'unavailable'},
                    'binary_sensor.heating_boiler_active':{state:'unavailable'}
                })""",grid)
                text=page.locator('[data-controller-health]').inner_text()
                assert ('Немає електромережі' if grid=='off' else 'підтвердження електромережі') in text
                assert 'бракує актуальних' not in text
                assert page.locator('.forecast-plot svg path').count()>0
                assert page.locator('.plan-card .session').count()>0
                for width in (320,390,1440):
                    page.set_viewport_size({'width':width,'height':900})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.evaluate("""setHeatingScenario({
                'input_select.heating_mode':{state:'Спостереження'},
                'sensor.heating_controller':{state:'Спостереження',attributes:{quality:true,mode:'Спостереження'}},
                'sensor.heating_grid':{attributes:{raw:'on'}},
                'sensor.heating_power_confirmed':{state:'6393',attributes:{timestamp:new Date().toISOString(),confirmation_pending:false}},
                'binary_sensor.heating_boiler_active':{state:'off'}
            })""")
            page.locator('nav [data-tab="overview"]').click()
            assert 'Опалення працює' in page.locator('.hero-status h1').inner_text()
            assert 'Спостереження' in page.locator('.status-kicker').inner_text()
            assert 'автоматичне виконання плану вимкнене' in page.locator('.hero-status h1 button').get_attribute('aria-label')
            assert 'Умовний план' in page.locator('.next-action').inner_text()
            if not page.locator('.overview-details[open]').count():page.locator('.overview-details>summary').click()
            assert page.locator('.boiler-card').get_attribute('data-heating')=='true'
            assert '6,4' in page.locator('.source-reading').inner_text()
            page.evaluate("""setHeatingScenario({
                'input_select.heating_mode':{state:'Ручний нагрів'},
                'sensor.heating_controller':{attributes:{mode:'Ручний нагрів',manual_upper_status:'active',manual_upper_target:22.2}}
            })""")
            assert 'Ручний нагрів' in page.locator('.status-kicker').inner_text()
            assert '22,2' in page.locator('.next-action').inner_text()
            page.evaluate("""setHeatingScenario({
                'input_select.heating_mode':{state:'Ручний нагрів'},
                'sensor.heating_controller':{state:'Ручний нагрів',attributes:{mode:'Ручний нагрів',manual_upper_status:'complete',manual_upper_target:22.2}},
                'binary_sensor.heating_actuation_permitted':{state:'off'},
                'binary_sensor.heating_boiler_active':{state:'off'},
                'sensor.heating_power_confirmed':{state:'0',attributes:{timestamp:new Date().toISOString(),confirmation_pending:false}}
            })""")
            assert 'Верхню межу досягнуто' in page.locator('.next-action').inner_text()
            page.evaluate("""setHeatingScenario({
                'input_select.heating_mode':{state:'Автоматичне керування'},
                'sensor.heating_controller':{attributes:{mode:'Автоматичне керування'}},
                'sensor.heating_system_settings':{attributes:{values:{...mockHass.states['sensor.heating_system_settings'].attributes.values,boiler_power_mode:'fixed_9'}}},
                'sensor.heating_power_model':{state:'fixed_9',attributes:{equipment_version:20}},
                'sensor.heating_forecast':{attributes:{equipment_version:19}}
            })""")
            assert 'Обрано' in page.locator('.source-modes').inner_text()
            assert '9 кВт' in page.locator('.source-modes').inner_text()
            if not page.locator('.next-action[open]').count():page.locator('.next-action>summary').click()
            assert 'оновленим профілем' in page.locator('.next-action .plan-card').inner_text()
            assert page.locator('.plan-card .session').count()==0
            for width in (320,390,1440):
                page.set_viewport_size({'width':width,'height':900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not errors, errors
            # Phone WebView: touch, high pixel density and rotation in-place.
            mobile=browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True,device_scale_factor=3)
            phone=mobile.new_page()
            phone.goto(f'http://127.0.0.1:{server.server_port}/tests/browser-fixture.html')
            phone.wait_for_selector('.forecast-plot svg')
            phone.locator('.overview-details>summary').tap()
            for size in ({'width':390,'height':844},{'width':844,'height':390},{'width':360,'height':800}):
                phone.set_viewport_size(size)
                wait_for_chart_layout(phone)
                assert phone.evaluate('document.documentElement.scrollWidth <= innerWidth'), ('mobile',engine,size)
                chart=phone.locator('.forecast-plot svg')
                assert 240<=chart.bounding_box()['height']<=280
                assert chart.locator('text').first.evaluate('el=>parseFloat(el.getAttribute("font-size"))*el.getScreenCTM().a')>=10.5
                phone.wait_for_selector('.history-plot svg')
                phone.locator('.history-plot').tap()
                phone.wait_for_selector('.history-crosshair',state='attached')
                assert 'Котел:' in phone.locator('.history-card .history-readout').inner_text()
            phone.locator('nav [data-tab="model"]').tap()
            phone.wait_for_selector('[data-comparison-line="forecast"]')
            phone.locator('[data-comparison-days="1"]').tap()
            assert phone.locator('[data-comparison-days="1"]').get_attribute('aria-pressed')=='true'
            phone.locator('[data-comparison-days="7"]').tap()
            assert phone.evaluate('comparisonRequests.at(-1).end-comparisonRequests.at(-1).start')==7*86400
            phone.locator('.comparison-plot').tap()
            assert 'Фактична' in phone.locator('.comparison-readout').inner_text()
            phone.evaluate('''() => {
                const end=Math.floor(Date.now()/1000)-3600;
                const groups=[1,6].map(horizon=>({horizon,equipment_version:8,physical_mode:'auto',
                    basis:'sensor_report',periods:{7:{count:3,mae:.12}},
                    daily:[[new Date(end*1000).toISOString().slice(0,10),.12,3]]}));
                setHeatingScenario({'sensor.heating_power_model':{attributes:{equipment_version:8,profile:{physical_mode:'auto'}}},
                  'sensor.heating_controller_quality':{attributes:{observation_cohort:null,accuracy_revision:null,
                    last_completed_cycle:{start:end-28800,end,energy_complete:true,known_energy_kwh:11.25,prestart_kwh:18},
                    accuracy_periods:{as_of:end,rolling_groups:groups}}}});
                mockHass.states=panel.hass.states;
            }''')
            phone.locator('[data-comparison-days="0"]').tap()
            phone.wait_for_function('panel.comparisonPending===null')
            assert '11,25' in phone.locator('.report-energy').inner_text()
            phone.locator('.report-trend summary').tap()
            phone.locator('[data-trend="1"]').tap()
            assert phone.locator('.report-trend circle').count()==1
            assert phone.evaluate('document.documentElement.scrollWidth <= innerWidth')
            mobile.close()
            browser.close()
            print(f'{engine}: browser checks passed: extended forecast toggle, physical modes/independent watts, equipment settings without device commands, compact grouping/order/heights, boiler and five fireplace states, conditional forecast warnings, unavailable energy, unique IDs, ten widths, touch/rotation, stable charts and current diagnostics.')
    finally:
        server.shutdown()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--browser',choices=('chromium','webkit'),default='chromium')
    main(parser.parse_args().browser)
