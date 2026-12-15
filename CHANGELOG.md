# 0.6.20 — Захист KWS та прозоре навчання

- Після повернення мережі контролер перевіряє свіжість даних KWS. Втрата телеметрії не вимикає чужий ручний нагрів; підтверджена аварія й надалі має пріоритет.
- Оновлення теплової моделі враховують межі зміни за 7 і 30 днів і зберігають можливість відкату. Непідтверджений сонячний внесок не зменшує план нагріву.
- «Історія» показує, чого навчилася модель і чому даних може бракувати. Виміряний комфорт відокремлено від планового; об’ємні технічні атрибути більше не записуються в Recorder, але доступні наживо.
- Після тимчасового відкату зміни теплової моделі не губляться в межах збереженого журналу. Якщо частину історії втрачено, нові теплові параметри не застосовуються, поки вона потрібна для перевірки лімітів.
- «Переважно вночі» спочатку шукає безпечний нічний нагрів. З 07:00 до 23:00 денний догрів захищає нижню межу, не женеться за денною ціллю. Видима ручна команда має пріоритет і в резервному режимі.

# 0.6.19 — Компактна історія опалення

- На одній часовій шкалі видно температуру, межу комфорту, збережений прогноз, відключення та нагрів. Додано підсумок за ніч і порівняння споживання з планом.
- Динаміка похибки за 30 днів враховує лише перевірені прогнози. Технічну діагностику перенесено в налаштування.

# 0.6.18 — Облік KWS, теплове навчання та прогноз

- Пакетну енергію розподіляємо за режимами лише за безперервними узгодженими вимірами фаз. Лічильник лишається джерелом загальної енергії.
- Історія порівнює початковий план, останній план до старту, умовний AUTO та завершений цикл. Застарілий текст замінює локальний звіт.
- Для навчання використовуємо довші інтервали й незалежні короткі спостереження у прогалинах. Окремо показуємо похибку за виміряними входами й залишковий денний прогрів.
- Планувальник зберігає перевірені сеанси за практично рівноцінної альтернативи. Блокування та перевірки безпеки чинні.
- Додано масштаб 6/12/24 год і умовний прогноз до 48 год за наявності даних, виміри за останню годину, історичну похибку та повторне завантаження графіка після помилки.

# 0.6.17 — Циркуляція, KWS і сонячна оцінка

- Помилка команди циркуляції не переводить котел у резервне керування.
- Перевірка температурного прогнозу використовує виміряну фазну потужність між звітами KWS. Пакетний звіт лічильника не підміняє миттєву потужність і не дає дозволу на нагрів.
- Панель показує умовний сонячний внесок за незмінного плану. Навчання зберігає придатні спостереження для того самого обладнання після оновлень теплової моделі. Неперевірена оцінка не зменшує нагрів.

# 0.6.16 — Оптимізація пам’яті контролера

- Розрахункові процеси запускаються без імпорту компонентів Home Assistant, потрібних лише для налаштування інтеграції.
- Прострочені результати історії звільняються у штатному циклі. Зведення історії зберігає метадані й лічильники, а пагінація лишається незмінною.
- Прибрано зайве копіювання під час порівняння стану сенсорів і виконання діагностики.

# 0.6.15 — Пріоритет нічного опалення

- «Переважно вночі» планує денний нагрів за ризиком порушення нижньої межі до найближчого нічного вікна. Після ночі план переглядається за наявним тепловим запасом.
- Номінальний прогноз показує основний та умовний нічний AUTO в одному графіку. Умовні інтервали виконуються після чинної перевірки за живими вимірюваннями.

# 0.6.14 — Стійкість планування при зміні стратегії

- Якщо пошук вичерпано, контролер показує прогноз температури без додаткового нагріву й явно повідомляє про відсутній план.
- Застарілі сеанси та резерв AUTO втрачають право керувати після зміни умов. Помилки фонового розрахунку мають окрему діагностику й не переривають штатний цикл захистів.

# 0.6.13 — Фізичне навчання незалежно від способу керування

- Підтверджені інтервали KWS і температур під час зовнішнього ручного, штатного або автоматичного нагріву й охолодження використовуються для фізичного навчання; походження команд і статистика виконання плану залишаються окремими.
- AUTO може збирати виміряні ступені та нульову модуляцію під час підтвердженого зовнішнього запиту термостата. Без запиту, застарілих/суперечливих даних або втрати мережі нуль не вважається модуляцією. Незалежні holdout, захисти, планування, архів і чинний ритм навчання збережено.

# 0.6.12 — Причини блокування KWS

- Прямий KWS-режим більше не залежить від Deye: незалежний фізичний детектор мережі та фазові вимірювання єдині джерела дозволу. Фізична відсутність мережі та всі захисти залишаються чинними.

- Межі KWS узгоджено з чинними налаштуваннями захисту напруги; незалежний ранній відсік, гістерезис і апаратні аварії збережено.
- Налаштування програмної затримки готовності (120–900 с), зворотний відлік та конкретна причина відмови ручного нагріву. Довша апаратна затримка має пріоритет.

# 0.6.11 — Безперервна статистика точності

- Основний графік зберігає історію зіставних версій моделі; фактичний звіт дедуплікується між версіями, окремі умови не змішуються. Додано 7/14/30 діб і розбивку за версіями.
- Погодинна статистика відкривається в панелі через наявне з'єднання HA. Атрибути Recorder містять короткий підсумок, а умовні дорадчі сценарії мають окремі показники.
- Повторна симуляція зберігає опору останньої оптимізації. Після прийняття фонового плану контролер визначає активний сеанс за фактичним часом.
- Підсумок циклу розрізняє заплановане вікно, умовний резерв, запит, підтверджений нагрів і відомі обмеження мережі. HA сповіщає один раз після підтвердження нагріву за KWS після відключення.

# 0.6.10 — Відновлення нативного планування

- Нативний процес розрахунку використовує той самий фоновий алгоритм і формат результату, що й контролер. Збережено процесну ізоляцію та фізичні захисти.
- Додано перевірку валідного плану через справжній нативний процес під час тимчасової відсутності мережі.

# 0.6.9 — Завершення нічного планування AUTO

- Після фонового `replay()` умовний резерв AUTO повторно формується й перевіряється на актуальному прогнозі; застарілий резерв не переноситься як дозвіл на нагрів.
- Тимчасова відсутність мережі або KWS більше не блокує математичне планування майбутнього нічного вікна, але фізична команда залишається під чинними захистами.
- Нічні проміжки заповнюються обмеженим послідовним пошуком: повний сценарій перевіряється першим, після його відхилення можуть бути прийняті безпечні часткові інтервали з урахуванням бюджету, температур і мінімальної тривалості.
- Панель показує доступний час, основний план, умовний резерв, залишок, очікуваний мінімум температури та конкретну причину невикористання.

# 0.6.8 — Нічний резерв AUTO та компактна статистика

- Розширено пошук безпечного нічного нагріву; невикористаний час може бути умовним резервом AUTO лише за актуальних вимірювань. Прогноз і фізичні захисти не послаблено. Втрата дозволу або зв'язку KWS негайно припиняє додатковий нагрів.
- Відновлення KWS після підтвердженого відключення враховує короткий проміжок невідомого стану мережі та завершення затримки захисту. Перезапуск HA без доказу причини вимкнення реле не дає дозволу на автоматичне замикання.
- Історія: основні показники й графіки відкриті, шість тематичних спойлерів, графічне представлення навчання, похибок, енергії та AUTO. Збережено деталізацію, дії та архів.
- Історичний імпорт виконується через executor Recorder. A/B сценарій AUTO відтворено синтетично; фактичний нічний результат та поведінка після перезапуску потребують перевірки на встановленій системі.

# 0.6.7 — Регулярна адаптація теплової моделі

- Теплове навчання незалежне від дозволу нагріву: малі корекції за новими вимірюваннями кожні дві години, без добового бар’єра. Використовуються наявні температурні вікна, невідома потужність не підміняється нулем.
- Одноразове історичне навчання через Recorder за попередні десять завершених ночей за історією налаштованого сенсора температури будинку. Контролер не аналізує формулу чи склад джерела; поріг каміна +1 °C змінюється окремо в HA helper. Немає нового сховища чи окремого контролера.
- Відокремлено консервативний прогноз комфорту від теплового ризику каміна. Перепланування при відновленні живлення та нормалізації напруги. AUTO використовує підтверджений електричний профіль як явно попередню оцінку до повної сертифікації.
- Збережено фізичні захисти, облік енергії та архів, включно з виправленням backup 0.6.6. Повний replay приватного архіву, фактичне приймання AUTO та замір повного перезапуску HA ще не підтверджено; контроль після встановлення обов'язковий.

# 0.6.6 — Сумісність архіву з резервним копіюванням HA

- На час штатного backup призупиняється лише обслуговування архіву рішень; керування котлом, навчання та облік енергії не блокуються. Після звичайного завершення чи помилки обслуговування відновлюється.
- Тимчасові файли стану, телеметрії й запису навченої моделі використовують наявний виключений staging-каталог, якщо він доступний. Постійні файли, коефіцієнти, формати й журнал команд не мігрують.
- Це вузьке виправлення відтвореного збою видалення архіву. Відомі гонки зміни розміру постійних файлів, SQLite sidecars та скасування backup залишаються; повна гарантія відновлення не заявляється. Після встановлення потрібен контрольний backup HA.

# 0.6.5 — Кваліфікація навчання та стан моделі

- Теплове навчання приймає фізичний звіт зовнішньої температури віком до 90 хвилин. Вимоги оперативного прогнозу, KWS і захистів збережено.
- «Історія» розрізняє поточні умови збору та відсів останнього аналізу, пояснює очікування профілю AUTO. Панель підписує фактичне джерело температури; калібрування резервного термостата ізольовано за джерелом.
- Виправлення резервного копіювання відкладено до 0.6.6; поведінка сховища та командного журналу відповідає 0.6.4. Відомий ризик гонки з HA backup залишається.

# 0.6.4 — Джерела вимірювань і нова історія

- Джерела температури й погоди можна змінити в налаштуваннях інтеграції. Початкові прив’язки доступні для відкату. Коефіцієнти моделі, захисти, облік енергії та архів збережено.
- Вкладка «Історія» показує стан моделі й навчання, точність прогнозу від 1 до 48 годин, порівняння з незмінною температурою за парними даними, факт і прогноз температури та останній цикл опалення. Технічні подробиці доступні в згорнутому блоці.
- Нове джерело формує окрему вибірку перевірок. Перерахунок шаблону потрапляє до навчання тільки за наявності своєчасного фізичного свідчення. Історичну перевагу над еталоном не відновлюємо із заднім числом.

# 0.6.3 — Теплові вікна та пріоритет нічного нагріву

- Короткі обмежені пропуски вимірювань KWS можуть враховуватися під час підбору теплових коефіцієнтів. Незалежна перевірка прогнозу використовує повні вимірювання. Захисти, навчання AUTO і фактичний облік енергії збережено.
- «Переважно вночі» спочатку планує нагрів у 23:00–07:00 з ранковим резервом. Денний нагрів можливий для зменшення дефіциту нижньої температурної межі. Чинні обмеження перегріву та графіка відключень збережено.
- Польове A/B теплового навчання перенесено на період після окремо погодженого встановлення. [Перевірки й маршрут відкату](https://github.com/dragonidf/ha-heating-ai/blob/v0.6.3/docs/tasks/thermal-learning-night-priority.md).

# 0.6.2 — Навчання модуляції котла AUTO

- AUTO навчається на підтверджених вимірюваннях KWS та обратки. Короткі прогалини виключаються з інтегрування. Для електричного навчання достатньо 85% покриття з максимум 45 с втрат. Мережа й напруга мають пройти штатну перевірку.
- Окремі електричні контрольні сеанси та незалежна теплова перевірка на 1 і 3 години передують атомарному застосуванню профілю. Коефіцієнти теплової моделі можуть залишатися чинними. Збережено автоматичний моніторинг, обмеження й відкат.
- Поточний прогноз та планувальник використовують спільну функцію модуляції. До застосування профілю і в непокритих діапазонах прогноз енергії використовує 3 кВт. Верхній сценарій зберігає оцінку ризику щонайменше за 9 кВт.
- Панель відображає підтверджені покази, прогноз, застосування профілю та причини недостатньої вибірки. Коротка зміна точного ступеня не робить бінарний стан котла недоступним за наявності показу KWS.
- Чинну модель, лічильники, навчальні дані та архів збережено. Польове A/B перевіряється після окремо погодженого встановлення. [Нотатки перевірки та відкату](https://github.com/dragonidf/ha-heating-ai/blob/v0.6.2/docs/tasks/auto-modulation.md).

# 0.6.1 — Спрощена теплова модель й адаптивне навчання

- Вентиляційні пристрої вилучено зі збору даних, прогнозу, планування, адаптивного навчання та панелі Heating AI. Середній вплив вентиляції враховує загальний коефіцієнт тепловтрат будинку.
- Циркуляція зберігає автоматичне й ручне керування разом із каміном. Котел, прогноз, планування, навчання та облік енергії працюють незалежно від стану вентилятора.
- Початкові коефіцієнти збережено. Міграція відкриває нову ревізію для незалежної валідації та зберігає температурний запас прогнозу до підтвердження її надійності. Попередню валідацію збережено для відкату.
- Навчання використовує незалежні кімнатні звіти, підтримує окрему кваліфікацію коефіцієнтів і застосовує зміни лише після відкладеної перевірки. Фактичні навчальні вікна й точність перевіряються після встановлення.
- Збережено захисти котла, ручний нагрів, лічильники, історію та обмеження архіву. Маршрут відкату до 0.6.0 і результати контрольованих перевірок наведено у [завданні PR #85](https://github.com/dragonidf/ha-heating-ai/blob/v0.6.1/docs/tasks/ventilation-decoupling.md).

# 0.6.0 — Адаптивна теплова модель, прогноз та архів

- Уточнено підтвердження фактичного стану вентиляції, кваліфікацію незалежних навчальних спостережень і окрему валідацію параметрів. Сонячне тепло враховується консервативно, без неперевіреного кредиту комфорту.
- Окремий дорадчий прогноз на 48 годин із явним позначенням невідомих погодних умов і відключень; без додаткового керування обладнанням. Метрики точності за 7/14/30 діб із розподілом за горизонтом, походженням і версією моделі.
- Автоматичне безвтратне пакування холодних знімків: до восьми за спробу, не частіше ніж раз на 15 хвилин за підтвердженого простою, із перевіркою хешів, байтів, місця та мінімум 50% економії. Погодинний потоковий облік; без повторного повного обходу для кожного пакета. Очікування архівного завдання при завершенні контролера обмежене чотирма секундами; блокування запису зберігається до фактичного завершення I/O. Повний час перезапуску HA залежить також від диска й інших компонентів.
- Збережено один активний контролер, діючі захисти, ручний нагрів, енергетичні лічильники та механізми підтвердження й відкату навчання. Реальна точність і продуктивність підлягають контрольованій перевірці після встановлення.
- Перед відкатом до 0.5.24 необхідно безвтратно відновити змішаний архів у попередньому форматі (`tools/pack_decision_archive.py`); не підмінювати актуальний стан чи energy cursor старою копією.

# 0.5.24 — Адаптивне планування і щоденне навчання

- Уточнення нічного плану з консервативною перевіркою температури на всьому горизонті та опційний денний резерв (вимкнений за замовчуванням).
- Незалежні температурні звіти, щоденний цикл, контрольовані зміни floor_air, room_loss, floor_decay, heat_gain, хронологічний holdout, історія та атомарний відкат із захисною паузою.
- Калібрування KWS за інтегрованими вимірами; застосування тільки після окремої електричної та теплової валідації підтверджених команд, зі збереженням консервативної верхньої межі потужності та відкатом.
- Збереження прив'язки підтвердженого живлення вентиляції, якщо фізичний пристрій не змінено. Невідоме живлення не вважається відомим; коефіцієнт каміна без незалежних даних не змінюється.
- Стан, лічильники, ручні сеанси, захисти, компактні картки та чинні налаштування збережено. Навчання не потребує зовнішнього AI API. Після оновлення необхідно перевірити фактичне накопичення придатних даних і продуктивність на встановленому обладнанні.

# 0.5.23 — Пряме керування в компактних картках

- Автовідновлення KWS — видимий перемикач із підтвердженням чинним API налаштувань; не зберігає сторонні чернетки.
- Циркуляція — три видимі кнопки чинних режимів і штатний перемикач автоматики. Без прямих команд вентилятору чи котлу.
- Скорочено відступи, прибрано дублювання, збережено деталі, захищене керування реле й ручний нагрів. Додано браузерний acceptance-тест із даними зі скриншота production, перевіркою висоти та реальних запитів до тестового HA API.

# 0.5.22 — Компактне керування джерелами тепла (UI)

- Картки котла й каміна мають незалежну висоту; налаштування профілю, автовідновлення KWS, ручний нагрів і штатні режими циркуляції доступні з огляду. Без зміни чинної логіки керування, теплової моделі або захистів.
- Завантажувач UI читає локальний маніфест і завантажує файл з унікальним іменем за контрольною сумою. Для першого переходу необхідне оновлення сторінки з очищенням кешу старого завантажувача. Окремий інсталятор UI підтримує атомарну публікацію для тієї самої версії backend, перевірку контрольної суми і відкат.
- Marketplace-пакет 0.5.22 містить той самий обчислювальний backend, що й 0.5.21; відмінності — інтерфейс, його упаковка та метадані версії. Застосування UI без рестарту залежить від оновлення статичних файлів і клієнтського кешу; версія вже завантаженого Python runtime залишається попередньою до наступного штатного перезапуску.

# 0.5.21 — Відмовостійкість KWS та електромережі

- Втрата зв’язку KWS відокремлена від підтвердженої аварії. Обмежене утримання чинного нагріву до п’яти хвилин за незалежного підтвердження безпеки; новий нагрів за кешованими даними не дозволяється.
- Ввід і KWS резервують фазову напругу лише повним свіжим набором; відома небезпечна фаза не маскується. Недоступність Deye не блокує підтверджену іншими джерелами мережу.
- Опційне одноразове відновлення KWS після підтвердженого знеструмлення, зафіксованої аварії зниженої напруги та її зняття, за двох придатних джерел напруги і підтвердженого OFF котла. Ручне вимкнення, невідомі дані та аварія блокують автозапуск. За замовчуванням вимкнено.
- Стан реле та автовідновлення в картці котла; ручне керування через стандартне HA-вікно сутності за придатних умов. Модель, ручні сеанси, фізичні захисти та облік непідтвердженої енергії збережені.

# 0.5.20 — Поновлення реального навчання і контроль архіву (після окремого дозволу)

- Придатні періоди з підтвердженим OFF реле рекуператора або витяжки враховуються, навіть коли окремий датчик живлення не налаштований. ON при невідомому живленні та змішані невизначені інтервали залишаються виключеними; вигаданого тепла чи витрати повітря немає.
- Штатне дворазове навчання обробляє вже зібрані вікна і під час відключення електромережі лише для аналітики. Застосування коефіцієнтів потребує всіх попередніх live-гейтів, незалежної перевірки 1/3 год і можливості відкату.
- На вкладці «Історія» показані причини відмови від вікон, підтверджені звіти кімнатного датчика, окремі останні *адаптивні* застосування та збережена точність прийнятих коефіцієнтів.
- До 90% ліміту діагностичний архів безвтратно стискає не більш ніж один закритий день за шість годин; екстрене стискання за 90% із попереднім коротким retry збережено. Додано склад архіву за знімками і журналами через наявний погодинний обхід без нового процесу та масиву файлів у RAM.
- Не змінено фізичну модель, формули планувальника, графіки нагріву, safety-перевірки, автоматизації, KWS/лічильники та ручні сеанси. Приватну історію не видаляємо.
- Нову точність на реальному будинку можна підтвердити тільки після накопичення незалежних вікон; встановлення та перезапуск HA — лише після окремого дозволу.

# 0.5.19 — UI статусу автоматичного навчання (без змін керування)

- На вкладці «Історія» компактна картка «Самонавчання моделі» показує активну версію, поточний стан/gate, незалежні вікна та хвилини, MAE кандидата за 1/3 години, останнє успішне застосування, наступний аналіз і причину відкату.
- Спроби старого алгоритму збережені у згорнутій історії й не маскують стан нового. Відсутні величини відображаються як «—», а не як нульова похибка.
- Не показувати застарілий перемикач «Застосовувати перевірені пропозиції» як керування новим навчанням: він до нього не прив'язаний. Стани helper, алгоритми, час аналізу, безпека, облік енергії й команди котлу не змінені.
- Тести на збирання даних, підтверджене застосування, відкат, порожні дані й відсутність неправдивого перемикача; нова панель зібрана штатним build_ui.

# 0.5.18 — адаптивне навчання в одному контролері

- Штатне навчання використовує незалежні виміри кімнати й підтверджену потужність KWS. Поточна модель керує опаленням, доки кандидат не пройде перевірку прогнозів на 1 та 3 години.
- Оновлення коефіцієнтів обмежене за величиною й частотою. За підтвердженого погіршення контролер атомарно повертає попередні коефіцієнти й призупиняє їх оновлення на сім діб.
- Старий архів телеметрії обмежено 32 МіБ. Під час скорочення зберігаються найновіші повні записи. Дані навчання, стан моделі й журнали команд та енергії зберігаються окремо.

# 0.5.17 — резервний вимірюваний прогрес ручного нагріву при недоступному загальному KWS

- За відсутнього або несвіжого накопичувального лічильника KWS ручний запит допускається тільки з підтвердженими свіжими вимірюваннями A/B/C та всіма чинними захистами. Номінальні оцінки потужності не використовуються.
- Такий сеанс рахує фактичні кВт·год лише за послідовними свіжими вимірами трьох фаз без додавання до лічильника; якщо свіжі вимірювання зникають на 60 с — запит примусово зупиняється. Наявні сеанси з валідним накопичувальним лічильником не змінені.
- UI показує джерело прогресу; регресійні тести охоплюють недоступність KWS, відсутню фазу, пропуски, завершення за лімітом та нормальний маршрут.
- Збережено захисти напруги, мережі, температури, журналу команд, графіка відключень та watchdog; глобальний облік, планування і навчання без змін.

# 0.5.16 — оптимізація обчислень Heating AI без зміни керування

- Винесено незмінні погодні, сонячні, вентиляційні та часові параметри з внутрішнього циклу пошуку плану; скорочено дублювання при перевірці кандидатів і режимів котла 3/6/9 кВт.
- Контрольний бенчмарк у процесі розрахунку: три плани та одна рекомендація потужності — 59,71 → 4,80 с CPU (−92,0%). Це лабораторний результат на фіксованих сценаріях, не вимір усього Home Assistant чи міні-ПК.
- Збережено кількість кандидатів, точні прогнозні траєкторії й межі сеансів у золотих порівняннях, логіку ранкового резерву, графіків відключень і переходів часу. Частота запусків, алгоритми керування обладнанням, захисти, KWS, облік енергії та навчання моделі не змінені.
- Перевірки: 717 Python-тестів, 66 JavaScript-тестів, native smoke та GitHub CI. Живий HA не оновлювався до окремого дозволу власника.

# 0.5.15 — виправлення запуску додаткового нагріву

- Якщо в UI відсутній entry_id, запуск і зупинка отримують його з зареєстрованої панелі Home Assistant. Без підтвердженого ідентифікатора команда не надсилається.
- Додано регресійні тести прямого та резервного маршруту, запуску, зупинки та відсутнього ідентифікатора. Backend, захисти, планування і KWS не змінено.

# 0.5.14 — негайний ручний додатковий нагрів

- Активний явний запит додаткового нагріву пропускає лише 15-хвилинну паузу OFF → HEAT. Планові нагріви зберігають паузу.
- Захисти температури, напруги, KWS, журналу команд, мережі та завчасне вимкнення перед відключенням не змінено.
- Додано регресійні тести реального шляху виконання команди, включно з відключенням через 10 хвилин та неактивним ручним запитом.
- Прогрес додаткового нагріву оновлюється за інтегралом свіжих вимірів трьох фаз KWS. Накопичувальний лічильник (звіт приблизно раз на 15 хв) показується окремо; ліміт спрацьовує за першим із двох, без складання або номінальних оцінок.
- Повторні незмінені звіти лічильника не скорочують вікно перевірки стрибка. Пропущені та несвіжі виміри потужності не екстраполюються; глобальний облік і навчання не змінено.

# 0.5.13 — додатковий нагрів за фактичною енергією KWS

- У розкривному блоці «Наступний нагрів» додано вибір 1–40 кВт·год, запуск і зупинку додаткового сеансу та показ прогресу за накопичувальним KWS.
- Для додаткового сеансу тайм-аут враховує мінімальну номінальну потужність 3 кВт і 30 хв запасу на звіти KWS; ліміт нагріву після повернення мережі не змінено.
- Запит проходить через той самий native V1 writer, перевірки мережі, напруги, журналу команд, стану котла й температурних обмежень; фізичну потужність котла не перемикає.
- Додаткове тепло не переписує планові сеанси; якщо плановий нагрів уже починається, котел не вимикається під час передачі керування. Ручна зупинка без планової потреби залишається пріоритетною.
- Накопичувальний облік KWS і історія плану збережені; прогнози, на які вплинув ручний нагрів, не використовуються для оцінки похибки автоматичного плану.
- Перезапуск завершує незакінчений ручний запит без повторного увімкнення. Коли KWS недоступний, скинувся або не підтвердив нові виміри, сеанс завершується без використання припущених кВт·год.
- Додано unit-тести лімітів KWS, перевірки native-контролера й мобільного UI. Встановлення у робочий HA виконується тільки за окремим дозволом власника.

# 0.5.12 — план і факт без зміни графіка нагріву

- Відновлено збереження початкового енергетичного плану після перевіреного фонового перерахунку. Початковий план лишається незмінним при наступних перерахунках.
- Для нових аналітичних баз додано `report_only`: вони не активують `cycle_energy_budget` і не запускають примусове перепланування. Попередні бази збережені без зміни поведінки.
- У звіті та історії коректно зазначено факт за KWS і окремо енергію з невизначеним режимом; старі відсутні плани не відновлюються вигаданими даними.
- Виправлено повторне відписування обробника зупинки Home Assistant (#59); без змін температурних формул, захистів, команд котла та накопичувальних лічильників.
- Тести: план/факт, CI Python 3.12/3.13, нативний Home Assistant та браузерні перевірки; активація нового енергобюджету не входить до релізу.

# 0.5.11 — стабільний нагрів перед відключенням

- Завершення нагріву за 10 хвилин до відключення за графіком; 15 хвилин підтвердження після початку відключення/відновлення мережі не змінено.
- Розпочатий автоматичний сеанс захищено від звичайного перепланування протягом перших 10 хвилин, включно з дозволеним передвідключальним нагрівом поза нічним вікном.
- Втрата мережі, перегрів, ручна пауза, закінчення дозволеного вікна й обов'язкова зупинка перед відключенням зберігають пріоритет і негайно зупиняють нагрів.
- Оптимізатор не починає сеанс, для якого до найближчої обов'язкової зупинки недостатньо 10 хвилин.
- Перевидання незмінного графіка з новим часом оновлення не скидає поточний план.
- Додано регресійні перевірки коротких циклів, зміни плану, граничних моментів, ручних режимів та відновлення мережі.

# 0.5.10 — фактична мережа і захисна пауза за графіком

- За 15 хвилин до запланованого відключення контролер зупиняє нагрів, включно з коротким циклом та fallback.
- Якщо світло фактично є всупереч графіку, після 15 хвилин від початку планового відключення та 15 хвилин підтвердженої мережі контролер може використовувати цей інтервал у тепловому плані.
- Будь-яка втрата або невизначеність мережі скасовує дозвіл; після перезапуску підтвердження накопичується заново.
- Опублікований графік залишається незмінним; позаграфікові сеанси відображаються як умовні. Перевірка повторюється безпосередньо перед командою котлу.
- Додано регресійні тести часових меж, втрати мережі, fallback і стабільності планування.

# 0.5.9 — fireplace circulation cool-down stop

- Stop automatic fireplace circulation after the near-fire sensor cools by at least the start delta from its measured peak while the strong negative trend persists for at least 15 minutes (or three configured cooldown periods).
- Keep circulation off through residual localized heat until measured renewed warming is confirmed; preserve manual, overnight, inverter and boiler behavior.
- Add regression coverage for lingering heat, a fresh ignition, interrupted cooling, and short reloads.

# 0.5.8 — review candidate, not deployed

- Prepare seasonal Astral solar geometry once per day; retain hourly cloud coverage and stop carrying old sunshine beyond its actual hourly interval.
- Smooth physical-model proposals (alpha 0.20), cap cumulative local-day coefficient changes at 5%, and retain holdout/prospective rejection and rollback.
- Exclude independently corroborated room-source disagreements from learning; treat signed short-lived residuals as diagnostics/upper-risk only, without unverified comfort credit.
- Align STOP, planner and retained-session upper-risk trajectories; preserve the frozen STOP prediction and observed-window peak with source-quality diagnostics.
- Real withheld-day 1h/3h accuracy and reconstruction of the 15 November incident remain unverified without telemetry. Preserve current v6; no production migration or installation.

# 0.5.7

- Compact smartphone overview with daily actual/planned energy, on-demand heating plan and two adjacent heat-source cards.
- Restore the residual-fireplace forecast lane; reduce chart/history height and move monthly energy into an inline summary.
- Open source readings in Home Assistant more-info; keep critical failures visible while comfort detail stays under boiler details.
- UI-only update: preserve the 0.5.6 backend, including 0.5.5 reservation sequencing, journal and safety protections.

# 0.5.6 — 2026-11-14

- Deliver the modular Modern UI/UX redesign for Overview, History and Settings.
- Preserve the complete 0.5.5 controller backend, safety gates, command ledger,
  planner and Offline Plan Recovery behavior without new polling or Recorder load.
- Add responsive Chromium/WebKit coverage, accessibility checks and final visual
  regression protection for compact mobile and desktop heat-source cards.

# 0.5.5

- Serialize thermostat setpoint/mode stages until durable command echo; repeated control ticks wait without duplicate reservations.
- Unconfirmed PREPARED/SENT commands retain history and recover through timed, verified safe STOP. Safety and manual interlocks remain enforced.

# 0.5.4 — 2026-11-14

- Mark reconciliation OFF as a controller-owned expected command, preventing its echo from selecting Observation as a false manual override.
- Hold ordinary automatic actions while the journal is fenced so a normal low-target OFF cannot supersede a pending verified-OFF recovery command.
- Resolve retained ledger-related fallback diagnostics only after verified reconciliation; preserve incident counts and manual thermostat priority.
- Preserve the existing UI, safety gates, command journal schema, KWS readiness and energy origins. Version metadata only in frontend.

# 0.5.3 — 2026-11-14

- Recover durable HEAT fences using one journalled STOP, fresh OFF evidence and bounded retries; retain SQLite schema v1 and all unresolved evidence.
- Qualify KWS contactor, protection and voltage before HEAT. Honor restored system settings and pre-reload post-grid-return acknowledgments; never toggle the breaker.
- Isolate fan failures, preserve manual authority, cancel pending thermostat calls during shutdown, and verify heating from measured KWS phase power.
- Add honest recovery/comfort health diagnostics and opt-in bounded fallback bias; invalidate contradicted calibration.
- Preserve energy origins/deltas, planner policy and existing UI layout/API. Frontend version marker only; PR #44 redesign is not included.

# 0.5.2 — 2026-11-14

- Retry reconciliation of a persisted durable ledger fence once after a fresh native runtime restart.
- Preserve voltage, KWS, manual mode, thermostat and single-writer protections; add a restart regression test.

# 0.5.1 — 2026-11-14

- Make equipment command echo reconciliation idempotent when the blocking
  service path and HA state listener confirm the same command concurrently.
  Prevent duplicate `HA_ECHO` ledger conflicts and the resulting HEAT fence.

# 0.5.0 — 2026-11-13

- Bound history comparison requests with a one-shot server watchdog and a human-readable timeout result; late executor callbacks are ignored safely.
- Add a clear 25-second UI retry/error state, reduce recurring panel re-render work, and compact fireplace/circulation cards into a responsive two-column mobile layout.
- Preserve existing control structure, safety guards, history ranges, markers and no-new-polling behavior.

# 0.4.13 — 2026-11-13

- Reduce the bounded telemetry tail used by interactive history comparisons to 16 MiB, keeping the graph responsive on large archives without adding polling or HA load.

# 0.4.12 — 2026-11-13

- History comparison reads only the requested telemetry tail instead of scanning the full archive, keeping the existing 31-day limit and background execution.
- Persist fireplace phase/activity in telemetry and show a compact, human-readable fireplace lane in the history chart alongside planned and actual boiler heat.
- Clarify history loading status and bundle the UI/data improvements without new polling or a full HA Core restart.

# 0.4.11 — 2026-11-13

- Expose explicit heartbeat freshness and single-writer state in diagnostics.
- Bound unchanged power telemetry publications to reduce Recorder load while preserving material transitions immediately.
- Bundle the next quality-plan P0 improvements without adding polling or requiring a full HA Core restart.

# 0.4.10 — 2026-11-13

- Show controller problems in human language with clear warning/error highlighting, explain the affected sensor and safe fallback, and hide internal ledger exception names from the main status banner.
- Keep the existing safe control behavior and update only the panel presentation.

# Changelog

## 0.4.9 — 2026-11-13

- Journal the bounded fenced STOP recovery through PREPARED/SENT/HA_ECHO before clearing the durable fence; preserve the existing 15-second tick and no-restart policy.


## 0.4.8 — 2026-11-13

- Recover a fenced durable command ledger with one bounded STOP from the existing control tick after a runtime command failure. Avoid duplicate recovery commands and avoid adding polling or HA restart requirements.


## 0.4.5 — 2026-11-13

- Simplify the home forecast chart and retain the extended forecast horizon when available.


## 0.4.4 — 2026-11-13

- Carry V1's existing blackout-preheat exception through replay using exact authorised intervals tied to the unchanged published outage schedule. Arbitrary day heating and outage overlap remain blocked.
- Preserve preheat evidence in references and stress replays, preventing endless recomputation of a valid V1 plan.
- Allow180s for read-only three-mode power advice; retain60s for one plan.


## 0.4.3 — 2026-11-13

- Initialize spawn workers with the installed custom-component root; submit process startup outside HA's event loop.
- Reproduce HA's package-loader isolation in both process and real-HA regressions.
- Resolve the retained notification fault only after a successful fault-notification dismissal; retain its history/count.


## 0.4.2 — 2026-11-13

- Run pure plan and power-advice calculations in spawn workers, outside HA's Python GIL. Preserve V1 numerical algorithms, input validation, job IDs and command boundaries.
- Stop worker processes when the native controller unloads; add a real spawn/serialization/error regression.


## 0.4.1 — 2026-11-13

- Exclude notifications and missing entity targets from physical command echo checks, fixing recurring NoneType.lower exceptions and unintended temporary AUTO incidents.
- Allow short HA state I/O closures directly on the HA loop for asynchronous Recorder verification; keep synchronous controller computations in the executor.
- Add regressions for both production tracebacks; preserve model, private history, thermal decisions and energy accounting.

## 0.4.0 — 2026-11-12

- Package the complete V1 controller as a native Home Assistant Marketplace integration. Preserve the existing thermal planner, KWS counter accounting, comfort settings, manual pause, AUTO/fallback, one-shot, fireplace and fan logic; adapt only platform I/O and module imports. Synchronous callbacks run serially outside the HA event loop and expensive searches retain their immutable-input workers.
- Import the private V1 model, telemetry and full decision archive without replacing their source. Keep the original state bytes and checksums; store active data outside the Marketplace code directory. Require a disabled legacy app/watchdog and stopped legacy heartbeat before takeover; revoke and close the native writer if a legacy heartbeat reappears.
- Add an actual voltage interlock: KWS lower limit +6 V and upper limit −5 V, inclusive. With 190/260 V this stops at 196/255 V, requires all phases in 201–250 V for 30 s to recover, then retains permission until an actual trip threshold is crossed. Manual observation stays non-actuating; UI names the phase, measured voltage and reason.
- Attach the installable ZIP to the immutable release only after the main-branch test workflow, including full native startup against HA 2026.11, succeeds. Preserve private state across subsequent store updates.

## 0.3.23 — 2026-11-11

- Preserve the hardware energy interval when a repeated value carries a newer report timestamp. Add a regression for a delayed energy increment immediately following a fresh unchanged report; opt-in KWS deployment remains manual.


## 0.3.22 — 2026-11-11

- Add opt-in KWS phase measurement (Tuya Local) with unit/freshness checks, voltage-supported quiet zeros, existing nominal hysteresis and 20-second stage confirmation. Preserve unknown readings; never use the delayed aggregate power sensor.
- Anchor hardware-counter deltas to the existing accumulated total in state.json; preserve the anchor across restart, reject out-of-order/implausible readings and confirm resets without subtracting historical energy. Never integrate phase watts in parallel. Preserve interval bounds across repeated counter readings and split tariff allocations at hourly boundaries; allocations remain estimates.
- Activation: after updating through HACS, choose «KWS · прямий фазовий вимір і лічильник» in System settings → boiler accounting source. Keep the physical boiler profile unchanged. No production configuration was changed during preparation.


## 0.3.21 — 2026-11-03

- Batch command-loop reads into a thread-local Home Assistant snapshot to avoid repeated synchronous event-loop round trips while numerical workers are busy. Refresh the snapshot immediately before dispatch so grid, permissions and thermostat checks use current states; preserve native namespace/domain semantics and clear snapshots after success or failure.
- Keep same-frame synthetic publications visible to subsequent reads, including fallback status. Add regressions for cached reads, mutation isolation, worker isolation, fresh dispatch permissions and exception cleanup, plus per-stage and snapshot timing diagnostics for live verification.

## 0.3.20 — 2026-11-03

- Move thermal searches and 3/6/9 kW advice into managed AppDaemon executor jobs with immutable input snapshots, single-flight dispatch and coroutine completion. Keep measurements, energy accounting, thermostat/fan guards, heartbeat and current status in the 15-second command loop. Reject superseded results; replay accepted sessions against current measurements and absolute timestamps before publication or execution.
- Ignore a delayed watchdog/own-command thermostat event only when it predates the latest command and the actual thermostat still matches that command. Preserve detection of genuine manual changes. Fix repeated power-confirmation loss after controller delays without extending the bounded energy hold or filling unknown intervals; checkpoint state during background planning.
- Give fresh measured boiler power priority in the main card and boiler card. Distinguish observation from automatic execution, show an ongoing physical heating session instead of a contradictory future start, and preserve unknown/stale values as unavailable. Add background-job and command-loop timing diagnostics.
- Publish a saved boiler profile immediately, including after restart; use the persisted selection in the card, invalidate sessions from the previous profile, and mark its displayed forecast as pending until the replacement plan arrives. A profile selection describes the boiler and does not physically switch its TENs.

## 0.3.19 — 2026-11-02

- Keep the 24-hour thermal forecast and future heating plan available when electrical measurements disappear during an outage. Separate forecast inputs from execution eligibility: unknown power remains unknown in accounting and learning, and off/unknown grid still forbids heating commands.
- Continue the existing stored-heat observer when the return sensor disappears during grid interruption, explicitly mark the estimated return basis, and require valid room/outdoor temperatures and a usable stored estimate. Recompute on actual grid-state transitions so a restored supply cannot reuse a pre-outage command without reassessment.
- Explain grid loss before the generic missing-measurements warning. Add regressions for off/unknown supply, missing watts, missing return probe, safe recovery, a full real-planner curve, and narrow-screen forecast/plan visibility.
- Preserve compact history array positions through AppDaemon serialization: use a non-null cycle placeholder and an explicit null sentinel, keeping gaps distinct from zero. Reproduce the actual HA payload and verify both decoders after transport sanitization.

## 0.3.18 — 2026-11-02

- Fix history dispatch on AppDaemon installations where all worker threads are pinned. Use coroutine entry/result callbacks and offload blocking read/publication work with asyncio.to_thread, preserving the immutable history snapshot and request lock. No AppDaemon thread configuration or heating-control changes are required.
- Reproduce the v0.3.17 failure against the exact AppDaemon 4.5.13 dispatcher; verify the async path with no unpinned workers. Add regressions for event-loop responsiveness, result publication from the immutable snapshot, and visible worker exceptions.

## 0.3.17 — 2026-11-02

- Classify the fresh, aligned household-group balance as measured balance instead of nominal fallback. Preserve independent=false, the derived-balance basis, and explicit estimates for held standby or appliance-stage reserve. Count measured and estimated increments together without losing prior counters or reconciled energy; allow fresh group measurements through existing calibration and validation gates.
- Complete 24-hour temperature checks at a curve endpoint using explicitly labelled interpolation between nearby real reports. Never extrapolate a frozen forecast or fill missing measurements. Keep prospective checks across reloads and queue 36/48-hour checks when the original calculation covers them, independently of power and unpublished outage schedules. Show pending checks separately from completed evidence.
- Expose the existing calculation beyond 24 hours through a compact separate outlook sensor and a dashboard horizon switch. Keep the control plan and the default 24-hour view; no additional planner search or invented future sessions.
- Serve history requests outside the controller thread using immutable read snapshots and a dedicated request lock. Add an opt-in, lossless compact page encoding with the existing request/range/result checks and compatibility for older open panels. On the same 3,003 archived items, reduce transfer from 59 to 28 pages and about 395 to 205 kB; benchmark results are local, not a production network-latency claim.

## 0.3.16 — 2026-11-02

- Add two non-overlapping inlet balances: household meter groups with local/cloud aliases as the primary source, and individually metered appliances as the reserve. The reserve supports up to eight consumers, including dishwasher, washer and dryer. Never subtract appliances twice inside their parent groups or Deye LOAD/GRID. Preserve signed-grid, actual supply and per-phase TEN capacity checks.
- Label both methods as derived estimates. Keep the original power timestamps for explicitly held quiet standby with fresh same-device voltage; unavailable readings remain unknown. Debounce by stage rather than changing residual watts. Preserve the thermal model and exclude estimated energy from exact-power learning.
- Add audited, idempotent Recorder energy reconciliation with evidence hashes, baseline/overlap/range checks, a state backup and atomic persistence. Restore dated rolling/monthly/cycle totals separately from measured energy without rewriting initial plans, telemetry or frozen forecasts. Failed saves roll back the correction.
- Keep existing boiler power/mode/energy helper IDs; document migration of their energy source to the canonical controller total without importing the old integrator offset. Update source diagnostics and calculated-power captions.

## 0.3.15 — 2026-11-02

- Show missing actual energy as unavailable when an incomplete cycle has no accounted energy and unknown measurement time. Do not present an unmeasured night as 0.00 kWh in current or completed cycle cards. Preserve genuine complete zero-consumption cycles and calculated nominal energy. Add a frontend regression; no controller or accounting algorithm change.

## 0.3.14 — 2026-11-02

- Keep a labelled control prior from fresh inlet total and signed GRID when quiet/stale input-phase watts prevent nominal accounting. Phase wattage and all consumer readings still gate accounted energy; actual grid voltage/permission guards stay authoritative. Missing or unverified signed GRID and contradictory totals remain unsafe. Reproduce the live post-heating quiet-phase case without generating watts or kWh.
- Prefer a time-aligned cloud alias over an asynchronous local value. Preserve phase zero and signed boolean flags through AppDaemon settings transport so the source configuration can be edited and saved again. Add live-fixture and adapter regressions.

## 0.3.13 — 2026-11-02

- Collect the inlet/return-temperature validation window for native thermostat AUTO demand as well as controller-owned heating. A validated physical AUTO profile can now flag a sustained electrical/model contradiction during native operation; provisional profiles remain explicitly provisional. Add an adapter regression without controller ownership. Preserve separate automatic/native/manual nominal subtotals in history and label nominal energy deviations as approximate, rather than measured lower bounds. Reject material GRID export while inlet export-sign semantics are unverified, preventing absolute phase readings from creating a false TEN stage.

## 0.3.12 — 2026-11-02

- Add inlet-based nominal boiler accounting independent of Faza 1/2/3. Validate active-power units, real report ages, alignment and aggregate/phase consistency. Subtract each configured physical consumer once, using fresh local/cloud aliases as alternatives; keep signed Deye GRID separate from LOAD/battery and reject conflicting aliases.
- Require a thermostat heat request or a setpoint gap of at least 0.5 °C. Match only the selected fixed 3/6/9 kW stage (or a genuine pause); AUTO identifies electrical stages and cross-checks a continuous return-temperature window against a validated profile. Uncalibrated modulation stays explicitly provisional.
- Enumerate unknown consumer phase allocations without assuming Faza names identify input phases. Reject more than one nominal 3 kW TEN per phase, unrelated residuals, stale/missing consumers and contradictory readings. A conservative control reserve can retain planning with fresh core data, but never creates accounted heat or energy.
- Persist a separate nominal-energy counter seeded once from the existing total. Preserve legacy entities/history, classify all nominal kWh as calculated, bound sample holds and omit restart gaps. Keep calculated cycle spend separate from measured balance energy, subtract it from the soft remaining plan and exclude it from coefficient/modulation learning and independent accuracy claims.
- Show calculated heating/energy explicitly in the panel; expose the active method and validated source configuration under expert settings. Preserve permissions, grid checks, thermostat command verification, morning request credit, native fallback and rollback-compatible equipment persistence.

## 0.3.11 — 2026-11-02

- Add an opt-in control reserve for one unavailable load-group meter in the documented total/three-groups/inverter-GRID balance. Keep healthy groups and signed GRID measurements; leave the unmetered remainder as an interval, not measured boiler watts. No physical A/B/C mapping or double subtraction of appliances is assumed.
- Continue an explicitly approximate plan with a configured fixed 3/6/9 kW profile and thermostat request. Actual watts, energy and heating markers remain unknown; these assumptions do not train the model, invent historical energy or add unobserved heat to the floor inventory. Preserve grid, permission, sensor, outage and upper-temperature guards; use the hotter return-water proxy for the reserve coast safety check.
- Keep estimated morning request minutes separate from physically confirmed heating and prevent repeated minimum sessions solely due to missing metering. Label a successful reserve response as estimated, retain the native fallback on missing core sources, two failed groups, stale/contradictory data, unknown profile or failed thermostat commands.
- Add regressions for each failed group, stale/skewed sources, W/kW and signed GRID, 3 kW household loads, unchanged physical safety vetoes, floor inventory, response confidence and morning completion. Show the reserve explicitly without presenting assumed power as confirmed heating.

## 0.3.10 — 2026-11-01

- Size the default private journal budget from observed daily archive volume, the existing retention window, two extra days and 25% headroom. Expand only with verified free disk space, in 64 MiB steps, up to 1 GiB and at most 10% of space above the disk reserve. Explicit custom budgets remain fixed.
- Reserve at least 2 GiB / 10% of the disk for other applications; refuse new diagnostic writes when that reserve is reached. Preserve existing lossless compaction, snapshot checksums, file format, retention and protected history; no data migration or reset. Recompute capacity safely after restart and expose its basis/ceiling in diagnostics.
- Add regressions for retention headroom, restart, fixed limits, low/unknown free space and the hard ceiling. This storage change does not modify thermal planning or allow unknown power to become measured.

## 0.3.9 — 2026-11-01

- Show measured archive-budget usage separately from free disk space in model quality diagnostics; preserve protected history and the existing retention policy.
- Separate audited grid presence from local load-meter availability. A live production check found all three input voltages and Deye confirming supply, while stale/unavailable local branch meters forced grid `unknown`. The audited policy now requires all three fresh input-voltage readings plus the existing Deye/connection guards. Missing/stale/low input voltage, incomplete phase bindings and actual grid loss remain unsafe; the legacy policy retains its prior behavior.
- Keep power-balance faults unknown: this correction does not substitute missing load measurements, certify boiler watts or invent consumed energy. Add red regressions for the false unknown, stale input with fresh local meters, missing phase bindings and unchanged outage/inverter/legacy guards. No Deye, Zigbee2MQTT, source entities or other application settings are changed.

## 0.3.8 — 2026-11-01

- Preserve immutable advance temperature forecasts independently of physical boiler starts. Select the latest original issue at least 12 hours before the checkpoint, disclose its real lead, and retain actual observations beyond the forecast tail through the next local window, including DST. Add prospective 1/3/6/12/24-hour checks using real sensor-report timestamps and persisted original curves.
- Replace oversized history attributes with authenticated, read-only, range/cursor pages; retain compact summaries and receipts in HA. Generate the static expert-settings schema with the frontend. Compact the current forecast without changing private planning inputs or archives: no repeated per-point sessions, session-average display power, one current observation and full technical evidence in the private journal.
- Keep the immutable initial cycle energy reference even when some measurements are unknown; subtract known spend before planning the remainder. Record plan increases, projected comfort changes and completed-cycle quality; distinguish partial fact from savings and preserve safety above the soft budget. Add observed execution timing/duration and source/coverage diagnostics without resetting counters or coefficients.
- Derive room-age warnings and rejection limits from observed reporting cadence within the owner's maximum; validate thermostat fallback age and bias. Reject a prepared heat command if its temperature source disappears before dispatch. Report audited source freshness from the same readings used for control, retain contradictory measurements, and distinguish a grid-confirmed inferred zero from an independent meter reading.
- Keep unhealthy/stale Svitlo data and unknown tomorrow coverage conditional. The old missing-schedule preference remains loadable but cannot certify an unhealthy source as normal; healthy, fresh no-restrictions mode remains available. Actual grid state, outage parsing and emergency protections stay authoritative.
- Simplify the overview around comfort, next heat, same-cycle initial plan/fact and the 24-hour forecast. Keep source details collapsed; put the forecast comparison first on Model/AI, with zoom, comfort/events, cycle details and separate analytical reports. Group basic/additional/expert settings, add staged Undo and transactional save rollback, and support HA themes, 320px screens, 44px targets and 200% text.
- Expand regression, generated, pairwise and two-client browser coverage. Full release evidence and physical limitations: [QA audit](docs/qa-audit-2026-11-01.md). Synthetic tests and offline counterfactuals do not establish real energy savings; verify new completed cycles separately.

## 0.3.7 — 2026-10-31

- Retry the normal full plan on the next controller tick when all required inputs recover from a missing-input temporary-auto fallback. Avoid an unnecessary five-minute native-auto hold after a probe/meter comes back. Healthy ticks retain the normal interval.
- Explain which inputs caused a new fallback. Preserve legacy fallback state, command/control-failure retry deadlines, manual pauses, actual-grid checks, measurement freshness/skew/confirmation, temperature limits and switching protections. Do not issue hardware commands from the recovery tracker.
- Add regressions for the real unknown-probe recovery path, partial recovery, asynchronous 63-second power reports and protected command/manual/grid failures. Model coefficients and energy history remain intact.

## 0.3.6 — 2026-10-31

- Recover the temperature comparison after a missed HA state push, panel detach/reconnect, WebView resume or network restoration. Read the completed result through a bounded REST fallback, accept matching shared-entity date ranges and redraw even when HA reuses its state object.
- Pin comparison dates while a request is in flight so a five-minute clock boundary cannot discard the response. Refresh rolling dates only when starting another request. Cancel pending timers on detach and retain valid comparison data.
- Add regression/browser checks with deliberately suppressed state pushes and an interrupted load; verify initial loading and recovery without manually injecting a hass acknowledgement. Heating control, model coefficients, counters and private history remain unchanged.

## 0.3.5 — 2026-10-31

- Preserve the frozen temperature forecast through the post-heating coast when an accounting window changes while the boiler is still heating. A continuous measured ON state is not another physical start, an unconfirmed later start cannot truncate an existing original forecast, and the heating tail cannot occupy tomorrow's forecast slot. Add backend/frontend regressions for the live07:00 boundary case; control and energy accounting remain unchanged.

## 0.3.4 — 2026-10-31

- Replace cycle-only temperature comparison with a calendar chart: actual and immutable advance forecasts on one timeline, default last seven days, 24-hour/30-day presets and custom dates in the HA timezone. Add touch/keyboard inspection and explicit forecast coverage/gaps.
- Read original, checksum-verified issued forecasts from the private decision archive and actual temperatures from telemetry, including evidence collected before 0.3.3. Never rerun the model to fill history, substitute a later forecast, or infer a physical heating start across a measurement gap. Preserve existing frozen comparisons and restart persistence.
- Load history through the AppDaemon executor without blocking heating ticks or changing plans, settings, model coefficients or energy counters. Retain the legacy cycle event contract.
- Fix delegated comparison-button clicks. Verify real range changes, custom dates across DST, touch controls, missing forecasts and observation gaps in regression/browser tests.

## 0.3.3 — 2026-10-31

- Preserve the energy-derived floor inventory during heating; a cooler return pipe no longer erases delivered heat. Bound counter deltas and do not invent heating across unobserved gaps. Model coefficients and canonical energy history remain intact.
- Execute future plan segments between full calculations and recheck their expiry at dispatch. Coalesce power callbacks and ignore unchanged outage metadata to reduce queued work. Actual grid, temperature limits, manual ownership and minimum on/off protections remain authoritative.
- Persist initial, current and observed cycle energy separately; subtract spent energy from the planning reference and prefer staying within it among equally safe candidates. Preserve legacy baselines, expose unknown intervals, counter resets and concrete deviation evidence.
- Record prospective temperature forecasts and freeze the one issued 12 hours before a confirmed heating start. Preserve a month of cycle comparisons through restart, expose period selection, break missing observations and explicitly mark absent advance data without reconstructing it.
- Simplify the overview, remove duplicate power advice and technical search text, consolidate warnings and show a compact plan/fact comparison. Put detailed execution and metering on the AI tab. Deficit messages use the same curve/limits and state their time, depth and relation to the visible horizon.
- Keep save acknowledgements through restart, reconcile persisted matching settings after a missed acknowledgement, allow bounded retries and retain visible success feedback. Disk failures do not report success. Add regression, incident replay and responsive browser checks. Physical consumption accuracy remains pending the next completed site cycle.

## 0.3.2 — 2026-10-30

- Save equipment changes without validating untouched, hidden model coefficients against HTML step increments. Keep the request pending through long controller computations so a delayed acknowledgement clears the saved draft.
- Read a bounded, batched HA power snapshot with real report timestamps instead of relying on AppDaemon's state-changed cache for unchanged meter readings. Preserve freshness, unit, skew, fault and actual-grid checks; failed reads remain unknown, not zero.
- Suppress duplicate diagnostic decisions caused solely by measurement timestamps and running energy-ledger updates. Losslessly compress closed-day diagnostic logs under disk pressure, verify their checksums and preserve protected evidence and retention times. Expose the diagnostic budget and persistent storage error.
- Add regressions for saving 6 kW with learned coefficients, delayed acknowledgement, fresh unchanged reports, stale reports and API failure, duplicate decisions, journal pressure and interrupted compression. Keep physical boiler modes, model coefficients, energy counters and telemetry unchanged by the hotfix.
- Pin the browser-test runner to the supported Ubuntu image and declare timezone data explicitly for reproducible schedule checks.

## 0.3.1 — 2026-10-30

- Show boiler advice on the comfort hero and boiler card, including a labelled best alternative when none can fully meet comfort. Keep conditional advice separate from a sufficient plan.
- Replace typed ventilation bindings with existing HA relay/fan choices and friendly names. Group settings by control, comfort, boiler, heating hours, circulation and ventilation, with critical controls first.
- Add an explicit persisted forecast policy for missing schedules: assume available grid without altering actual grid guards or emergency signals; published outage intervals remain authoritative. Remove generic missing/partial schedule notices from the overview.
- Keep capacity-advice caching through unchanged schedule refreshes; real interval/status changes still invalidate it. Publish a compact signature rather than the full slot tuple.
- Preserve explicit zero and false values in the new equipment/ventilation sensor attributes across AppDaemon transport. Zero measured/estimated energy and zero balance watts must remain distinguishable from unavailable data in the panel and Recorder.
- Encode only the published attributes; canonical energy counters, control, forecasts and saved history remain unchanged. Add a regression reproducing transport filtering and checking that counters are not mutated.

## 0.3.0 — 2026-10-30

- Describe the physical 3/6/9 kW or AUTO boiler mode in revisioned persistent settings, separately from HVAC and measured watts. Selecting a mode never sends a boiler command; old installations remain explicitly unconfirmed until selected.
- Extend return-band power learning with mode/configuration separation, completed-session holdouts, instantaneous power-band distributions and thermal non-regression gates. Compare three like-for-like capacity plans; distinguish conditional nominal advice, search failure and an optimistic model insufficiency bound.
- Add audited A/B residual measurement with per-input freshness, time alignment, units, duplicate checks and explicit phase-map verification. In audited mode unknown stays unknown; no phase-count or thermostat-only fallback. Preserve low-voltage heating and unrequested consumption.
- Keep a restart-safe measured/estimated/unknown W×seconds quality ledger without rewriting existing energy totals or telemetry. Back up state, telemetry and allowlisted effective configuration before the idempotent equipment migration.
- Observe recuperator/bathroom relays without controlling them. Fit joint base/ventilation losses only with identifiable independent days and held-out improvement; retain the existing thermal model while evidence is insufficient.
- Keep the compact three-tab panel; add physical-mode advice, quality/energy diagnostics and validated equipment settings. Preserve strict hours, grid guards, manual ownership, watchdog and HACS workflow, including unavailable-forecast release verification.
- Add mode, metering, migration and browser regressions plus a separate nonlinear-house closed-loop checker. Physical energy accuracy and new AUTO/ventilation coefficients remain unverified until sufficient newly tagged site sessions exist; see [validation and operating notes](docs/power-ventilation.md).

## 0.2.15 — 2026-10-29

- Validate persisted forecast records, including explicit null observations; quarantine malformed diagnostic records without certifying them or blocking heating control.
- Isolate optional validation/reporting failures, preserve the primary traceback with bounded repeat logging, and keep recovery retry deadlines stable.
- Separate calculated plans, dispatched commands and confirmed thermostat application; retain causal incident fields when Recorder attributes are offloaded.
- Report controller, validation and storage health independently.
- Check every configured residual-balance power source and all fallback phase powers for freshness; voltage or a different phase cannot refresh a stale power measurement. Preserve and label power without an automatic request.
- Show primary fallback errors, applied-plan age, and stale versus unavailable or true-zero power in the existing panel.
- Provide a tested watchdog alignment that rechecks permissions and heartbeat before each command and preserves strict windows, upper limits and scheduled outages.


## 0.2.14 — 2026-10-27

- Зовнішнє тепло: підтвердження стійкості й нового повідомлення датчика, перевірка другого виміру, швидке зняття кредиту після зворотного стрибка; неперевірений прогрів не замінює гарантований нагрів. Верхній сценарій збережено для захисту від перегріву.
- Узгоджені actuator/min-on/min-off у плануванні, replay та dispatch; фізична мережа, верхня межа й інерційний перегрів мають пріоритет. Лічильники, модель, thermal coefficients, HACS та planning policy 4 збережені.
- Окремі frozen-plan, measured-input thermal, power/energy та post-stop peak diagnostics; потрібний довгий горизонт, причини відсіву, N/різні дні/вік. Відомий grid-off з нульовою потужністю не вважається оцінкою; duty-off не скасовує запит. Старі підтверджені резерви збережені.
- Часове покриття, прогалини, вік датчика, частка оціненої потужності й градусо-години; енергія циклу «виміряно + залишок», baseline та причини зміни. Часткові дані не видаються за повний підсумок.
- Optional read-only telemetry вентиляції з окремими relay/supply/unknown fractions; коефіцієнти повітрообміну без незалежних вимірювань не активуються. Окремі налаштовувані cold/low-solar та blackout shadow-сценарії не змінюють команди.
- Компактні подробиці чинної панелі без редизайну. Знеособлені регресії, приватні exact before/after replay 25–27.10 і незалежні 23–24.10; докази та межі фізичної точності в docs/audit-2026-10-27.md.

## 0.2.13 — 2026-10-21

- Навчання: точна межа ±20% без хибного float-відхилення та абсолютного допуску 0,005; збережений сукупний добовий ліміт, строгі фізичні межі й нульовий коефіцієнт. Виключено непевні/нехронологічні дані та відсутність реального поліпшення holdout.
- Кандидат більше не витісняє чинну перевірену модель до підтвердження парними годинними вимірами. Окремі датовані спроби/успіхи та зрозумілий статус на панелі; похибки не вигадуються. Пошкоджений state зберігається без перезапису й блокує команди; перезапис навчальної телеметрії атомарний.
- Фінальний dispatch повторно перевіряє фізичну мережу, верхню межу й ручні дозволи; fallback враховує денну верхню межу та чинне відключення. Ручна пауза без температури термостата не переводиться в auto.
- Сумісний запит повних атрибутів Recorder без presence-based фільтрів. Додано наскрізні регресії, обмежену числову матрицю, браузерну перевірку статусів навчання та CI-артефакт вимірювань часу/журналу. Межі доказів і порядок встановлення описано в docs/comprehensive-validation.md; фізичний нагрів не тестувався.

## 0.2.12 — 2026-10-21

- Уточнено нову діагностику денного порушення: хвилини та градуси рахуються від фактичної денної нижньої межі, без додавання запасу невизначеності. Загальний дефіцит резерву й алгоритм вибору плану не змінено. Додано регресію для температури вище межі, але нижче резерву, та для реального порушення.

## 0.2.11 — 2026-10-21

- Ранній нічний нагрів більше не забороняється лише тому, що кімната дотягне до 05:00. Ранковий пріоритет залишається м’яким: спочатку запас до наступного доступного нагріву та відновлення, потім пізніший час і вартість. Температурні захисти, дозволені години й чинні outage exceptions не розширені.
- За дефіциту — обмежений розширений пошук, вибір найменшого дефіциту серед перевірених варіантів. Версія пошуку скидає старий reference; збережений ключ перевірки не допускає повторного дорогого пошуку на однакових входах, зокрема після reload.
- У резерві й історії рішень: версія/статус пошуку, перевірені альтернативи, дефіцит, енергія нічного циклу, остання доступна подача енергії та фактично відхилені обмеження. Залишковий дефіцит не видається за доказ фізичної неможливості; панель показує тривалість і глибину денного порушення.
- Контрольна синтетична регресія на коефіцієнтах і модуляції з огляду 21.10: 5,81345 → 0 °C·год зі збереженими верхніми межами. Додано перевірки короткого ранку, холодного дня, перезапуску/кешу, старої політики та умовної достатності. Повний приватний live snapshot через доступний транспорт не прочитано; точний replay ним не підміняється.

## 0.2.10 — 2026-10-21

- Ранковий резерв прив’язано до поточного дозволеного циклу в часовому поясі HA: завтрашній слот не витісняє сьогоднішній; враховано секунди, перезапуск і DST.
- Перевірка запасу до наступного доступного нагріву з тепловою затримкою, окремими денними/нічними межами та пріоритетом зменшення дефіциту перед тарифом. Збережено верхні захисти, фізичну мережу й межі чинних outage exceptions.
- Автоматично виконані хвилини та кВт·год визначаються за підтвердженими вимірюваннями; ручний нагрів, невідомі інтервали й downtime не зараховуються. На панелі план і виконання показано окремо.
- Стабілізатор зберігає прив’язаний резерв і повторно перевіряє комфорт; одногодинний MAE не підтверджує довгий горизонт. Додано окреме накопичення перевірених похибок потрібних горизонтів та явний unknown за браку доказів.
- Компактна історія рішень до 8 КіБ, приватні відтворювані знімки перед зміною плану, ротація нового журналу й видима діагностика збоїв. Асинхронне читання Recorder перевіряє збереження атрибутів за однакового state; налаштування Recorder не змінюються.

## 0.2.9 — 2026-10-19

- Виключно візуальне оновлення Heating AI: панель успадковує кольори, шрифт, радіуси та поверхні теми Home Assistant, включно зі світлим/темним Material You. Прибрано жорстко задане зелене оформлення, декоративні градієнти й сяйво карток.
- Узгоджено типографіку, відступи, навігацію та поля трьох вкладок. Збільшено дрібні підписи; на телефоні поля мають шрифт 16 px та збережені touch targets. SVG-іконки замінюють різностильні символи в заголовку й кнопці оновлення історії.
- Картки нагріву та горіння зберігають делікатне червоне тонування, розпалювання/згасання — жовте. Графіки й легенди використовують спільні семантичні кольори; геометрія, часові шкали, вимірювання та історичні інтервали залишені без змін.
- Короткий відгук натискання та переходу перемикача без анімації телеметрії/графіків. Враховано `prefers-reduced-motion`, клавіатурний фокус, disabled-стани та світлу тему полів. Додано браузерні перевірки чотирьох тем, контрасту основного/другорядного тексту, успадкування радіусів і єдиних кольорів графіків.
- Алгоритми опалення, прогноз, пороги, системні параметри, API/сутності та HACS-координатор не змінюються.

# 0.2.8 — 2026-10-18

- Svitlo має три режими: `scheduled` для реального графіка, `normal` для підтвердженої свіжої відсутності обмежень і `unknown` для недоступного, застарілого, некоректного або аварійного джерела без графіка. Враховано реальний стан `No data` разом із `now_status: nosched` з Svitlo v2.9.3; порожні масиви самі по собі не є підтвердженням.
- У `normal` планувальник і повторна симуляція отримують внутрішнє покриття всього поточного горизонту без умовних сеансів. Реальні HA-дані не підміняються. Перехід режимів і зміна інтервалів скидають чергу перерахунку; вчорашні відключення не утримуються. Фактичний grid залишається обов’язковою умовою нагріву.
- Діагностика графіка містить `mode`, `source_available`, `source_fresh`, `emergency`, `reason`, `warning`. У нормальному режимі панель нейтрально показує відсутність планових відключень; частковий графік, невідоме джерело й аварійний advisory зберігають попередження.
- Унизу налаштувань — згорнутий блок «Системні налаштування»: 25 розширених параметрів/коефіцієнтів, доступ до 24 чинних helpers та 8 захисних констант лише для читання. Біля кожного пункту є доступна з телефона підказка. Відкриття й чернетки нічого не змінюють; явне збереження перевіряє межі, сумісність порогів та актуальність ревізії. Коефіцієнти проходять чинну перевірку моделі зі збереженням відкату.
- Значення за замовчуванням і захисти обладнання збережені. Явні зміни параметрів відновлюються зі стану поза HACS-каталогом після reload/update; приватний YAML, telemetry та лічильники не перезаписуються. Додано регресії режимів/переходів графіка, фізичної втрати мережі, покриття обох шляхів планування, системних налаштувань і мобільного UI.

# 0.2.7 — 2026-10-16

- У режимі циркуляції «Авто» вентилятор вимикається без запиту каміна/ночі незалежно від `fan_owned`, зокрема після reload/update зі старим `state.json`. Застарілий ON більше не позначається ручним запуском; ручний режим, три швидкості, перевірки живлення, захист оновлення та повторення команд збережено.
- Новий і утримуваний 24-годинні прогнози допускають до одного погодинного інтервалу (3600 с) без погоди наприкінці горизонту. `weather_missing_minutes` показує реальний дефіцит, або `null` за відсутності forecast; короткий хвіст використовує чинний температурний fallback без постійного попередження. Попередження про більший дефіцит, неповний графік мережі й аварійні відключення збережено.

# 0.2.6 — 2026-10-16

- Циркуляція каміна запускається при `delta >= 5 °C`; розпалювання від `2 °C` з трендом понад `+0.8 °C/год` саме по собі її не вмикає. Від `10 °C` є фаза «Інтенсивно горить»; тренд нижче `−0.8 °C/год` позначає згасання.
- Автоматичний запит завершується після п’яти безперервних хвилин нижче `3 °C`, або одразу при `delta < 4 °C` та тренді `<= −2 °C/год`. Повернення до `3 °C` скидає таймер; недоступний датчик прибирає запит, а довгі прогалини вимірювань не зараховуються до витримки. Після короткого перезапуску збережений таймер продовжується.
- Три налаштовувані рівні швидкості: 1 — ніч 23:00–07:00, 2 — стандартний день, 3 — інтенсивний день. Після згасання/ослаблення рівень 3 повертається до 2; ніч завжди має пріоритет. Чинні денна швидкість і нічна межа збережені; додано `fan_intense_speed` із початковим резервом 60% та підтримкою локального entity mapping.
- Діагностика циркуляції розрізняє джерела запиту, ручний запуск, належність керування контролеру й обраний рівень. У подробицях панелі видно час до вимкнення. Захисти ручного ввімкнення, резервного живлення, оновлення HACS і обмеження повторних команд збережено.
- Картки активного котла й горіння мають червоне тонування; розпалювання та згасання — жовте, відповідно до наявних тем і стилю.
- Налаштування ущільнено: денні/нічні температури, часи й три швидкості згруповані в колонки. Вкладка «Модель і ШІ» має компактні метрики, зведення, дії поруч і розгортання параметрів/діагностики замість постійних пояснень. Усі 25 елементів керування доступні.
- Регресійні тести охоплюють пороги, затримку, прогалини/перезапуски, команду зупинки через fake HA I/O, рівні швидкості та нічні межі. Браузерні перевірки охоплюють п’ять фаз каміна, червоне/жовте тонування й компактні вкладки на вузьких екранах.

# 0.2.5 — 2026-10-16

- AI-звіт синхронізується одразу після зміни налаштованого `ai_report`: окремий listener перевидає лише `sensor.heating_ai_summary`, зберігаючи `model`, `usable_samples`, `last_24h` і `last_result`. Черга планування й `next_compute` не змінюються. Спільне блокування публікацій та читання актуального helper захищають від перезапису застарілим callback.
- Головна панель ущільнена зі збереженням кольорів, типографіки й радіусів. Температура надворі перенесена до hero комфорту. Замість окремих малих карток — одна картка котла з фактичною потужністю, обраткою та енергією за 24 години; активність визначається вимірюванням, а не командою.
- Камін і циркуляція згруповані компактно: реальні фази «Неактивний», «Розпалювання», «Горить», «Згасає» мають окремі делікатні акценти; температура, різниця з кімнатою, стан і швидкість вентилятора поруч. Подробиці залишаються доступними через розгортання.
- Картку історії електромережі прибрано лише з UI. Backend entities, Recorder, алгоритм керування, thermal model і механізм HACS не змінюються.
- У прогнозі чотири компактні метрики, на телефоні — сітка 2×2; відсутня енергія показується як `—`. Постійні пояснення перенесено під info icon. Попередження показуються за неповного графіка мережі/погоди, зниженої точності чи аварійного стану.
- «План нагріву» йде відразу після прогнозу в DOM на всіх екранах. Часи сеансів і ранковий прогрів видно одразу, детальний розподіл енергії та умовних інтервалів розгортається на вимогу.
- Додано тести миттєвої синхронізації та паралельної публікації summary, усіх станів котла/каміна, умовних попереджень і недоступної енергії, DOM-порядку, унікальності ID, щільності, вузьких екранів і живого відображення AI-звіту.

# 0.2.4 — 2026-10-16

- Відновлено минулі інтервали нагріву: до появи нового датчика «котел працює» графік використовує збережену історію підтверджених ступенів потужності. Історія Recorder не змінюється.
- Замість стандартної історичної картки — адаптивний графік у стилі панелі: кімната, обратка й вулиця, окремі смуги котла та корисного тепла каміна на спільній шкалі часу, короткі підписи й час роботи.
- Періоди 6/12/24 години, перемикання температурних кривих, перегляд значень і станів дотиком або клавіатурою. Світла й темна теми, читабельні підписи на телефоні й ПК.
- Прогалини історії відображаються явно: штрихування станів, розриви температур, позначення неповних підсумків. Кеш, повторне завантаження й повідомлення про помилку з’єднання.
- Додано регресійні перевірки історії, мобільного перегляду й помилок. Оновлення встановлюється звичайною кнопкою HACS із уже налаштованим автоматичним координатором; логіка фізичного керування не змінюється.

# 0.2.3 — 2026-10-16

- Для встановлення з підключеним координатором HA оновлення починається звичайною кнопкою HACS: дозволи зберігаються, команди призупиняються, AppDaemon зупиняється на заміну файлів і запускається автоматично. Дозволи повертаються після перевірки версії, дев’яти модулів, нового heartbeat і політики планування. Журнал переживає перезапуск HA; невдала перевірка залишає команди вимкненими й показує сповіщення.
- Контролер відкладає ініціалізацію та фізичні команди, поки HACS повідомляє про завантаження. Налаштування, модель і локальні дані не переносяться.
- Циркуляція використовує окреме підтвердження резервного живлення вентилятора; зовнішня мережа більше не є обов’язковою, якщо резерв підтверджений і інвертор доступний. Додано перевірки недоступного вентилятора, обмеження повторів, збереження ручного запуску, підтвердження зупинки та ізоляцію помилок вентилятора від котла.
- Блок каміна компактний: стан, температура й фактична циркуляція; додаткові дані розгортаються на вимогу й залишаються відкритими під час оновлень.
- На графіку прогнозу є окрема смуга оцінки залишкового тепла каміна за чинним двогодинним згасанням моделі. На добовому графіку — фактичні смуги котла й каміна на спільній часовій шкалі. Недоступний датчик каміна показується як відсутні дані.
- Тести сценаріїв оновлення, циркуляції й блокування команд доповнюють чинні перевірки планування, моделі, енергії та браузерної адаптивності.

# 0.2.2 — 2026-10-16

- Графік прогнозу перебудовує координати під реальну ширину картки: підписи та висота залишаються читабельними на телефоні, у браузері й на ПК.
- Адаптація працює за шириною самої панелі, зокрема при відкритті бічного меню, вбудовуванні картки й повороті телефона.
- Нативні історичні графіки зберігають підключення під час оновлення показників; обмежено ширину вкладених карток і canvas.
- У мобільному блоці комфорт і температура розміщені ліворуч, рішення контролера — праворуч; прибрано дублювання статусу й збільшено зони натискання.
- Камін і циркуляція винесені перед графіками: стан, датчик, різниця з кімнатою, динаміка, корисне тепло, фактичний стан вентилятора, план швидкості, нічне обмеження та причина очікування. Кнопка одразу відкриває налаштування циркуляції.
- Повернуто ручне оновлення погодинної погоди. Звірено всі 24 елементи керування зі старих кліматичних панелей.
- Браузерні перевірки охоплюють десять ширин, мобільну емуляцію, поворот, розміри підписів, стабільність графіків, стани каміна та всі початкові елементи керування. Логіка опалення й дані не змінюються.

# 0.2.1 — 2026-10-16

- Міграція створює звичайний каталог із посиланнями на окремі файли HACS: стандартний сканер AppDaemon бачить усі модулі, тоді як посилання на цілий каталог він не обходить.
- Додано регресійний тест видимості дев’яти модулів у сканері; відкат перевіряє кожне посилання. 125 Python-тестів.

# 0.2.0 — 2026-10-16

- Вбудована українська вебпанель: огляд, добовий прогноз, графіки, усі чинні налаштування, навчання та журнал рішень.
- Адаптивний інтерфейс для телефона, планшета й комп’ютера; використовує авторизацію Home Assistant.
- Інтерфейс доставляється тим самим HACS AppDaemon-застосунком. Стабільний завантажувач підтягує файл із хешем версії після оновлення сторінки.
- `sensor.heating_ui` повідомляє версію, шлях завантаженого коду, контрольні суми модулів і адресу панелі.
- Утиліта первинного переходу на HACS: перевірка дублікатів, резервування коду, незмінні локальні налаштування й дані, перевірений відкат.
- 124 Python-тести, тести JavaScript і браузерні перевірки трьох вкладок на чотирьох ширинах.
- Логіка планування, захисти, коефіцієнти моделі та облік енергії залишаються чинними. Завантаження HACS саме по собі ще не перемикає старий робочий шлях: потрібна первинна міграція.

# 0.1.0 — 2026-10-16

- Ранковий сеанс резервується перед розподілом вечірнього нагріву.
- Ранній нагрів у пріоритетному плані — підтримка до доступного ранкового вікна, коли пасивне охолодження загрожує нижній межі.
- Нічна перевага — нижня частина заданого діапазону; денна — між цільовою і верхньою межею з чинними захисними обмеженнями.
- Стабілізатор повторно перевіряє плани без ранку; зміна політики скидає утримання старих планів.
- Збережено захист верхньої температури, інерції, мережі, каміна, ручного керування та резерву.
- 114 офлайн-тестів. Облік енергії та коефіцієнти моделі не змінюються.
