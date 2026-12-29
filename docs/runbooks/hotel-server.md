# Runbook: сервер отеля — установка, приёмка мер, день переезда

> Решение — [ADR-006](../adr/ADR-006-hosting-data-residency-kz.md), редакция 04.12.2026 (#1306):
> база пилотного отеля — на сервере отеля, туда переезжает гостевая копия
> ([pilot-copy.md](pilot-copy.md)). Пункты договора с отелем (его текст — вне репозитория):
> п. 4.3 — место хранения и конверт, п. 4.9.4 — акт приёмки мер, п. 8.4 — сервер и учётные
> записи, приложение 3 — меры И-1…И-11 (Исполнитель) и О-1…О-8 (отель).
>
> **Любая запись на сервер отеля — только по слову основателя**, шаги частей 2 и 4 выполняет
> окно с человеком. Адрес сервера, логин IT-специалиста и хосты в репозиторий не пишутся:
> здесь `<IP>` (локальный адрес сервера в сети отеля), `<учётка-отеля>`, `<ssh-хост>`,
> `<проверочный-хост>`, `<имя-сервера-отеля>` и `<имя-staging-сервера>` (вывод `hostname`);
> значения — в `docs/runbooks/hotel-server.md.local` (под `.gitignore`).

Порядок: 1 → 2 → 3 (акт подписан) → 4. Копия на staging-сервере обслуживает гостей до шага 4.2.

## 1. Требования к машине

По ним куплен сервер отеля и подбирается замена. Систему ставит основатель — шаг 2.0.

| Что | Требование | Почему |
|---|---|---|
| Процессор | x86-64 (amd64), 2 ядра | образ приложения собирается только под amd64 |
| Память | 4 ГБ; 6 ГБ — с документами гостя; до установки — проверка MemTest86 (2.0.3) | шесть контейнеров стека; антивирус для документов держит до 2,4 ГБ ([spec 0075](../specs/0075-guest-file-antivirus.md)); память без ECC ошибку не исправит и не покажет — брак ловится только проверкой |
| Диск | два одинаковых новых SSD от 80 ГБ — программное зеркало RAID1 (2.0.4); наработка и износ проверяются до данных (2.0.6) | отказ одного диска не останавливает чат и не теряет данные; база копии на 17.11 — 12 МБ ([pilot-copy.md](pilot-copy.md), «Репетиция на снимке»), основное место — образы, журналы контейнеров за 14 дней, бэкапы за 13 суток, снимок перед обновлением |
| TPM | TPM 2.0: у AMD Ryzen — встроенный (fTPM), у виртуальной машины — виртуальный | в нём ключ шифрования диска: сервер после перезагрузки открывает диск сам ([ADR-006](../adr/ADR-006-hosting-data-residency-kz.md), редакция 04.12, п. 8) |
| ОС | Ubuntu Server 24.04 LTS (22.04 допустима), чистая минимальная установка | под неё `ops/deploy/bootstrap-server.sh` |
| Учётная запись | первая учётная запись ОС (с sudo) — IT-специалиста отеля, с его SSH-ключом | учётная запись отеля по п. 8.4; Исполнитель заводит свою на шаге 2.1 |
| Сеть | постоянный локальный адрес; исходящие 443/TCP в интернет и 7844/TCP+UDP (туннель Cloudflare); входящих из интернета нет; из гостевого Wi-Fi сервер недоступен | И-2; О-3 |
| Виртуальная машина | допустима: систему виртуализации обслуживает отель (О-4) | — |
| Питание | ИБП желателен | отключение питания — простой гостевого чата |

Замер памяти копии: сервер с копией и staging вместе оставлял 1,8 ГБ свободными (17.11) —
отсюда 4 ГБ на один стек с запасом.

## 2. Установка

Шаг 2.0 — у самого сервера: монитор в разъём материнской платы, клавиатура, сетевой кабель, ИБП.
IT-специалист нужен к концу 2.0 (его ключ) и в конце дня (его пароль, 2.0.8). Шаги 2.1–2.4 — в сети
отеля, под учётной записью отеля с `sudo` (временный пароль из 2.0.4), шаг 2.5 — под `deploy`.

### 2.0. Система: от коробки до первого входа

Заранее, до приезда сервера:
- от IT-специалиста — логин его учётной записи (`<учётка-отеля>`), его открытый ключ SSH (файл `.pub`
  не секрет, его можно прислать мессенджером) и сеть сервера: постоянный адрес, маска, шлюз, DNS —
  или резерв адреса в роутере по MAC-адресу сервера (MAC виден на экране сети в 2.0.4); вместе с
  именем `<имя-сервера-отеля>` — в `hotel-server.md.local`;
- от поставщика — фото или снимки экрана его проверки сборки (память, диски, нагрузка с температурой)
  и сколько часов она шла: с этой цифрой сверяется наработка дисков (2.0.6);
- две флешки, от 1 ГБ и от 4 ГБ: всё на них сотрётся;
- на Mac — два пароля, сразу в менеджер паролей:
  ```bash
  openssl rand -hex 10    # пароль диска (2.0.4): 20 знаков, их вводят руками на сервере
  openssl rand -hex 8     # временный пароль учётной записи отеля — до конца дня установки (2.0.8)
  ```

#### 2.0.1. Флешки на Mac

Образы — только с сайтов производителей:
- Ubuntu Server 24.04 LTS — <https://ubuntu.com/download/server>, файл
  `ubuntu-24.04.N-live-server-amd64.iso` (на 15.12.2026 последний — 24.04.5). Не 26.04: под 24.04
  написан bootstrap, и тот же выпуск у staging. Сверка, `N` — из имени скачанного файла:
  ```bash
  cd ~/Downloads && curl -fsSLO https://releases.ubuntu.com/24.04/SHA256SUMS
  grep ubuntu-24.04.N-live-server-amd64.iso SHA256SUMS | shasum -a 256 -c    # …: OK
  ```
  Не `OK` — скачать заново; несошедшийся файл не записывать.
- MemTest86 Free — <https://www.memtest86.com/download.htm> (PassMark), из архива нужен
  `memtest86-usb.img`. Образ подписан для Secure Boot: подменённый не загрузится.

Запись — по одной флешке; прочие внешние диски от Mac отключить:
```bash
diskutil list external physical          # флешка — /dev/diskN, её размер
diskutil unmountDisk /dev/diskN
sudo dd if=memtest86-usb.img of=/dev/rdiskN bs=4m    # Ubuntu: if=ubuntu-24.04.N-live-server-amd64.iso
diskutil eject /dev/diskN
```
`dd` молча стирает выбранный диск целиком. `external physical` не печатает внутренний диск Mac,
но печатает любой подключённый внешний — поэтому лишние отключить, а `N` брать из строки с размером
флешки. Окно macOS «диск не читается» после записи — «Извлечь», так и должно быть.

#### 2.0.2. Первое включение и BIOS

Первое включение с новой памятью DDR5 — от одной до нескольких минут чёрного экрана: плата
подбирает режим памяти. Не выключать. Вход в BIOS — `Del` (или `F2`) сразу после включения; названия
пунктов у ASUS, MSI, Gigabyte и ASRock разные — искать по смыслу:
- **Главный экран:** память 32 ГБ, частота 4800 или 5200 (не 6000), в списке накопителей — оба
  SSD. Фото экрана — с версией BIOS, в `hotel-server.md.local`. BIOS в этот день не обновлять:
  обновление на части плат сбрасывает TPM, а ключ диска будет в нём.
- **EXPO (XMP) — выключен** (`Disabled` / `Auto`): разгон памяти даёт скорость, а не надёжность.
- **Restore on AC Power Loss — `Power On`** (у Gigabyte — `AC Back`): свет дали — сервер включился сам.
- **AMD fTPM — включён** (`Firmware TPM`, `AMD CPU fTPM`; раздел `Security` или `Trusted Computing`).
- Secure Boot и CSM — не трогать: обе флешки подписаны. Флешка не грузится с `Secure Boot
  Violation` — тип ОС `Other OS` или Secure Boot выключить.
- Пункты про сторожевой таймер (`Watchdog`, `WDT`) — не трогать: таймер чипсета включает система
  в 2.0.7. Запущенный из BIOS считает и во время загрузки и перезагружал бы сервер, ждущий пароля
  диска.

Сохранить (`F10`). Загрузка с флешки — меню загрузки (`F8` у ASUS, `F11` у MSI и ASRock, `F12` у
Gigabyte), строка `UEFI: <флешка>`.

#### 2.0.3. Проверка памяти — на ночь

Флешка MemTest86, все тесты по умолчанию: четыре полных прохода, на 32 ГБ — несколько часов. Итог —
`PASS` и ноль ошибок; фото итогового экрана — в `hotel-server.md.local`. Любая ошибка — `FAIL`:
Ubuntu не ставить, фото экрана с адресами ошибок, сервер — поставщику по гарантии. Исключение —
ошибки только в тесте 13 (Hammer Test): о них MemTest86 сам пишет, что это свойство чипов, а не брак;
тогда решать с окном по его тексту на экране.

#### 2.0.4. Установка Ubuntu — по экранам

Флешка Ubuntu, `Try or Install Ubuntu Server`. На экране сети нет проводного порта — ядро 6.8 не
знает сетевую карту (22.12.2026 так было с Realtek RTL8125D): перезагрузиться и взять вторую строку
меню, `Ubuntu Server with the HWE kernel`. Экраны и что выбрать:
1. **Language** — `English`: вывод команд в этом рунбуке — английский. **Keyboard** — `English (US)`.
   Предложено обновить установщик — `Update to the new installer`.
2. **Type of installation** — `Ubuntu Server` (не `minimized`: в нём нет привычных утилит),
   `Search for third-party drivers` — без галочки.
3. **Network** — проводной порт: `Edit IPv4` → `Manual`, значения от IT (`Subnet` вида
   `192.168.1.0/24`, `Address`, `Gateway`, `Name servers`) — или DHCP с резервом адреса в роутере. DHCP не ответил —
   адрес от IT вручную, а IT исключает его из раздачи.
   **Proxy** — пусто, **Mirror** — как предложено.
4. **Storage** — `Custom storage layout`; флешку не трогать. Диски разного размера — у большого
   раздела на обоих одинаковый размер, чуть меньше малого диска (22.12.2026: диски 1000 и 960 ГБ,
   разделы `2G` и `880G`).
   - первый SSD → `Use As Boot Device`, второй → `Add As Another Boot Device`: загрузочный раздел
     (ESP) и загрузчик — на каждом, сервер загрузится с любого диска;
   - на каждом SSD `free space` → `Add GPT Partition`: размер `2G`, Format `Leave unformatted`;
     затем снова `free space` → `Add GPT Partition`: размер пустой (всё остальное), `Leave unformatted`;
   - `Create software RAID (md)`: Name `md0`, RAID Level `1 (mirrored)`, оба раздела по 2G → `md0`
     → `Format`: `ext4`, Mount `/boot`;
   - `Create software RAID (md)`: `md1`, `1 (mirrored)`, оба больших раздела;
   - `Create LVM volume group`: Name `vg0`, Devices — `md1`, галочка `Create encrypted volume`,
     `Passphrase` — пароль диска с Mac, `Also create a recovery key` — без галочки (пароль им и
     служит);
   - `vg0` → `Create Logical Volume`: Name `root`, размер — всё, `ext4`, Mount `/`.

   Итог в `FILE SYSTEM SUMMARY`: `/` на `vg0` (encrypted), `/boot` на `md0`, `/boot/efi` на первом
   SSD. `/boot` вне шифрования не зря: загрузчик зашифрованный раздел не читает. `Done` → `Continue`.
5. **Profile** — `Your name`: `IT`, `Your server's name`: `<имя-сервера-отеля>`, `Pick a username`:
   `<учётка-отеля>`, пароль — временный с Mac. Первая учётная запись — IT-специалиста (п. 8.4, часть 1).
6. **Ubuntu Pro** — `Skip for now`.
7. **SSH** — `Install OpenSSH server` и `Allow password authentication over SSH` — с галочками
   (пароль по SSH нужен до 2.1, bootstrap его выключит); `Import SSH key` — нет: установщик берёт ключи
   только с GitHub и Launchpad, ключ IT кладётся в 2.0.5. **Featured server snaps** — ничего.
8. `Installation complete` → `Reboot Now`, вынуть флешку, `Enter`.

#### 2.0.5. Первый вход, ключ IT, ключ диска в TPM

Загрузка спрашивает пароль диска — ввести. Вход на консоли — `<учётка-отеля>` и временный пароль;
`ip -br addr` — адрес тот, что дал IT. Дальше можно с Mac: `ssh <учётка-отеля>@<IP>`.

Ключ IT-специалиста — с Mac:
```bash
ssh <учётка-отеля>@<IP> 'install -d -m 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys' < ~/Downloads/<ключ-IT>.pub
```
До 2.1 IT входит со своего компьютера `ssh <учётка-отеля>@<IP>` без вопроса пароля — ключ на месте:
bootstrap выключит вход по паролю.

На сервере — обновления и ключ диска в TPM, чтобы сервер после перезагрузки открывал диск сам:
```bash
sudo apt-get update && sudo apt-get -y full-upgrade
ls /dev/tpmrm0                                        # есть — fTPM включён (2.0.2)
sudo apt-get install -y clevis clevis-tpm2 clevis-luks clevis-initramfs
DEV="$(sudo blkid -t TYPE=crypto_LUKS -o device)" && echo "$DEV"    # /dev/md1
sudo clevis luks bind -d "$DEV" tpm2 '{}'             # спросит пароль диска
sudo clevis luks list -d "$DEV"                       # строка с tpm2 — ключ в TPM
sudo update-initramfs -u -k all
```
`'{}'` — ключ без привязки к состоянию загрузки: обновление ядра, загрузчика или Secure Boot его не
ломает, и ночная перезагрузка (2.4) проходит без человека. Цена — кто унёс сервер целиком, тот его
и загрузит; защищён снятый диск — списанный, отданный по гарантии, украденный (решение и довод —
[ADR-006](../adr/ADR-006-hosting-data-residency-kz.md), редакция 04.12, п. 8).

#### 2.0.6. Диски и процессор: наработка, износ, нагрузка

Брак или б/у диск под видом нового дешевле всего вернуть сейчас: данных нет, а позже замена — это
пересборка зеркала и простой чата. Команды — по SSH с Mac; что записать — в `hotel-server.md.local`.
```bash
sudo apt-get install -y --no-install-recommends smartmontools stress-ng lm-sensors
sudo smartctl --scan        # два SSD: /dev/nvme0 и /dev/nvme1 — NVMe, /dev/sda и /dev/sdb — SATA
sudo smartctl -x /dev/nvme0 | grep -iE 'model|serial|firmware|overall-health|critical warning|available spare:|percentage used|units written|power.on.hours|integrity errors|reallocated|pending|uncorrect|wear|life'
```
Последняя команда — для каждого диска из списка; нужной строки нет — весь вывод `sudo smartctl -x
<диск>`, без `| grep`. У нового диска:

| Что | NVMe | SATA | Новый диск |
|---|---|---|---|
| Здоровье | `SMART overall-health self-assessment test result` | то же | `PASSED` |
| Наработка | `Power On Hours` | `Power_On_Hours`, столбец `RAW_VALUE` | около суммы: часы проверки поставщика, ночь MemTest (2.0.3: диски под питанием), установка; на сотни часов больше — диск был в работе |
| Износ | `Percentage Used` | `Percentage Used Endurance Indicator`; нет её — атрибут износа производителя (`Wear_Leveling_Count`, `Media_Wearout_Indicator`, `SSD_Life_Left`, `Percent_Lifetime_Remain`), столбец `VALUE` | `0%`; у атрибута производителя `VALUE` — 100 |
| Записано | `Data Units Written`, объём в скобках | — | гигабайты, не терабайты |
| Ошибки носителя | `Media and Data Integrity Errors`; `Critical Warning` | `Reallocated_Sector_Ct`, `Current_Pending_Sector`, `Offline_Uncorrectable`, `Reported_Uncorrect`, столбец `RAW_VALUE` | `0`; `0x00` |
| Запас | `Available Spare` | — | `100%` |

Модель, серийный номер, прошивку, наработку и износ каждого диска — строкой в `.local`: по серийному
номеру при отказе одного диска понятно, какой из двух вынимать, и с ним идут по гарантии. Короткий
самотест — оба диска разом, пара минут:
```bash
sudo smartctl -t short /dev/nvme0       # и второй диск
sudo smartctl -l selftest /dev/nvme0    # строка Short — Completed without error
```
Строки ещё нет или `in progress` — подождать и повторить. Диск самотест не умеет (smartctl так и
пишет) — пропустить: таблица выше важнее.

**Процессор** — Ryzen 7 7700, все ядра 10 минут, температура раз в 30 секунд. Предел AMD — 95 °C
(страница процессора на amd.com, `Max. Operating Temperature (Tjmax)`, прочитано 21.12.2026).
Проверка идёт до сторожевого таймера (2.0.7) нарочно: таймер перезагрузил бы зависший сервер, и
зависание прошло бы незамеченным.
```bash
sensors | grep Tctl                     # датчик k10temp; в покое — десятки градусов
stress-ng --cpu 0 --verify --timeout 10m --metrics-brief & P=$!
while kill -0 "$P" 2>/dev/null; do sensors | grep Tctl; sleep 30; done
wait "$P"; echo "stress-ng: код $?"     # 0 — все ядра отработали, ошибок вычисления нет
uptime                                  # up больше 10 минут — сервер не перезагружался
sudo journalctl -k -b | grep -i 'hardware error'    # пусто
```
Прошло: код 0, `Tctl` всё время ниже 95 °C, `uptime` больше 10 минут, строк `hardware error` нет.
Максимум `Tctl` — строкой в `.local`.

**Не прошло** — дальше не идти, как с `FAIL` у MemTest86 (2.0.3): фото экрана или вывод команды — в
`.local`, сервер — поставщику по гарантии, пока на нём нет данных. Не прошло — это любое из:
диск с наработкой на сотни часов больше суммы из таблицы, износом больше 0 %, ошибками носителя или не `PASSED`; самотест
не `Completed without error`; код `stress-ng` не 0; сервер завис (экран и SSH не отвечают) или
перезагрузился; `hardware error` в журнале. `Tctl` дошла до 95 °C — процессор упёрся в предел и
сбросил частоту: это не брак процессора, а охлаждение, которое в тёплой серверной не справится, —
поставщику исправить (кулер, термопаста, вентиляторы корпуса) и проверку повторить. Вернулся с
новым диском — снова с 2.0.4: данных нет, переустановка проще ремонта зеркала; с новым
процессором или платой — с 2.0.2: ключ диска жил в fTPM прежнего процессора.

#### 2.0.7. Сторожевой таймер и проверка зеркала

Таймер в чипсете перезагружает сервер, если система зависла и перестала его сбрасывать:
```bash
sudo modprobe sp5100_tco && cat /sys/class/watchdog/watchdog*/identity    # SP5100 TCO timer
```
Ошибка (в `sudo dmesg | grep -i sp5100` — `Watchdog hardware is disabled`) — плата таймер
не даёт: строкой в `hotel-server.md.local`, дальше — `sudo reboot` и проверки ниже, кроме таймера
и зависания. Получилось:
```bash
printf '%s\n' '[Unit]' 'Description=Hardware watchdog driver sp5100_tco' 'DefaultDependencies=no' \
  'Before=sysinit.target' '' '[Service]' 'Type=oneshot' 'RemainAfterExit=yes' \
  'ExecStart=/usr/sbin/modprobe sp5100_tco' '' '[Install]' 'WantedBy=sysinit.target' \
  | sudo tee /etc/systemd/system/necturn-watchdog.service >/dev/null
sudo systemctl enable necturn-watchdog.service
sudo mkdir -p /etc/systemd/system.conf.d
printf '%s\n' '[Manager]' 'RuntimeWatchdogSec=30s' 'RebootWatchdogSec=10min' \
  | sudo tee /etc/systemd/system.conf.d/necturn-watchdog.conf >/dev/null
sudo reboot
```
Драйвер — своей службой: Ubuntu держит драйверы сторожевых таймеров в чёрном списке, и ни
`/etc/modules-load.d`, ни `/etc/initramfs-tools/modules` их не загружают (проверено 22.12.2026).

После перезагрузки — проверки:
- **диск открылся сам:** запрос пароля мелькнул или не появился, сервер дошёл до входа без ввода.
  Стоит на запросе — ввести пароль, повторить `clevis luks bind` и перезагрузку; снова стоит —
  переустановить (2.0.4) без `Create encrypted volume`, пока данных нет, и записать в
  [founder-review/](../founder-review/README.md): пароль на каждую перезагрузку оставлял бы гостей
  без чата;
- **таймер работает:** `sudo journalctl -b | grep -i 'hardware watchdog'` — `Using hardware watchdog
  'SP5100 TCO timer'…`;
- **зеркало собрано:** `cat /proc/mdstat` — у `md0` и `md1` по `[2/2] [UU]`; `resync` с процентом —
  первая синхронизация, дождаться конца; `_` вместо `U` — один диск выпал: дальше не идти;
- **зависание** — только при работающем таймере и только сейчас, пока данных нет:
  `echo c | sudo tee /proc/sysrq-trigger` (команда роняет ядро). Экран замер, через минуту сервер
  перезагрузился сам и сам открыл диск;
- **второй диск грузит:** меню загрузки (2.0.2) → строка второго SSD (`ubuntu` или `UEFI OS` с его
  именем) → сервер доходит до входа. Строки нет или не грузится — сказать окну до 2.1: при отказе
  первого диска сервер бы не встал.

#### 2.0.8. Пароли: учётная запись отеля и пароль диска

- **Пароль учётной записи отеля** знает только IT-специалист (О-5 приложения 3). Временный пароль
  основатель использует до конца части 2 (2.1–2.4 идут под этой учётной записью); в конце дня IT
  на сервере меняет его своим — `passwd`, — и временный из менеджера паролей удаляется. Аварийный
  доступ руководства, если IT недоступен, — забота отеля: IT пишет пароль на лист (имя сервера,
  логин, пароль, дата, подпись), запечатывает и отдаёт руководству в сейф; сменил пароль — новый
  конверт. Это конверт отеля, не конверт Исполнителя (4.4): в том паролей учётных записей нет.
- **Пароль диска** — Исполнителя: менеджер паролей основателя и копия в конверте 4.4. Нужен, только
  если TPM ключ не отдал: сброс fTPM при обновлении BIOS или сброс настроек, замена платы или
  процессора. Тогда сервер стоит на запросе пароля, пока его не введут на консоли.

### 2.1. Учётная запись Исполнителя, вход только по ключу (И-7)

На Mac основателя — ключ администратора (с паролем) и скрипт на сервер:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/hotel-server -C necturn-admin
scp ops/deploy/bootstrap-server.sh ~/.ssh/hotel-server.pub <учётка-отеля>@<IP>:/tmp/
ssh <учётка-отеля>@<IP>
```

На сервере. Ключ IT-специалиста уже лежит в его `~/.ssh/authorized_keys` — иначе после
bootstrap он войдёт только с консоли.

```bash
sudo useradd --create-home --shell /bin/bash deploy
sudo install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
sudo install -m 600 -o deploy -g deploy /tmp/hotel-server.pub /home/deploy/.ssh/authorized_keys
sudo usermod -aG sudo deploy
sudo passwd deploy            # пароль — только для sudo, в менеджер паролей основателя
sudo DEPLOY_USER=deploy DEPLOY_DIR=/home/deploy/hospitality-pilot \
  ROOT_AUTHORIZED_KEYS=/home/deploy/.ssh/authorized_keys bash /tmp/bootstrap-server.sh
printf '%s\n' 'PermitRootLogin no' 'KbdInteractiveAuthentication no' \
  | sudo tee /etc/ssh/sshd_config.d/11-necturn.conf >/dev/null
sudo sshd -t && sudo systemctl reload ssh
```

Bootstrap ставит Docker и `age`, кладёт `deploy` в группу `docker`, создаёт каталог копии с
`backups/`, открывает в `ufw` только SSH и выключает вход по паролю ([deploy.md](deploy.md), A2).
`ROOT_AUTHORIZED_KEYS` — ключ, без которого скрипт пароль не выключит: здесь это ключ `deploy`,
у `root` ключа нет. Его последние строки про GitHub-секреты к серверу отеля не относятся: CI
сюда не деплоит.

### 2.2. Журнал входа и команд (И-8)

```bash
sudo apt-get install -y auditd
sudo tee /etc/audit/rules.d/50-necturn.rules >/dev/null <<'EOF'
# И-8: каждая команда человека, вошедшего на сервер; auid — учётная запись входа, sudo её не меняет
-a always,exit -F arch=b64 -S execve -F auid>=1000 -F auid!=unset -k admin-cmd
-a always,exit -F arch=b32 -S execve -F auid>=1000 -F auid!=unset -k admin-cmd
-w /etc/audit/ -p wa -k audit-config
-w /etc/ssh/ -p wa -k sshd-config
-w /etc/sudoers -p wa -k sudoers
-w /etc/sudoers.d/ -p wa -k sudoers
EOF
echo '-e 2' | sudo tee /etc/audit/rules.d/99-lock.rules >/dev/null
sudo augenrules --load
sudo auditctl -s | grep enabled      # enabled 2
```

`-e 2` запирает правила до перезагрузки: выключить журнал тихо не может ни одна учётная
запись, а перезагрузка видна в `last reboot`. Поменять правила — правка файла и перезагрузка.
Журнал хранится файлами `/var/log/audit/` с ротацией по размеру (по умолчанию auditd — 5 файлов
по 8 МБ). В него попадают и ночной бэкап, и забор копий агентом — это команды учётной записи
`deploy`.

Журнал видит команду целиком, с аргументами, но не то, что набрано внутри интерактивной оболочки
(`docker compose exec app sh`, `psql` без `-c`): там видна только команда входа. Поэтому на
сервере отеля каждое действие — отдельной командой целиком.

### 2.3. Удалённый вход Исполнителя (И-2, И-7)

Отдельный туннель на хосте, не в стеке приложения: упавшее приложение не отрезает починку.

1. Cloudflare Zero Trust → Networks → Tunnels → Create tunnel (Cloudflared), имя `hotel-admin`;
   на сервере — пакет и служба (токен — из команды установки в панели):
   ```bash
   curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
   echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' \
     | sudo tee /etc/apt/sources.list.d/cloudflared.list
   sudo apt-get update && sudo apt-get install -y cloudflared
   sudo cloudflared service install <токен-туннеля>
   ```
2. Туннель → Routes → Add route → Published application: `<ssh-хост>.necturn.com`, Service —
   SSH, `localhost:22`.
3. Access → Applications → Add → Self-hosted, домен `<ssh-хост>.necturn.com`, две политики:
   Allow — e-mail основателя (вход одноразовым кодом на почту); Service Auth — service token
   `backup-fetch` (Access → Service Tokens; срок — год, записать дату в `hotel-server.md.local`)
   для агента забора копий (шаг 4.2, п. 7).
4. На Mac, в `~/.ssh/config`:
   ```
   Host <ssh-хост>.necturn.com
     User deploy
     IdentityFile ~/.ssh/hotel-server
     ProxyCommand /opt/homebrew/bin/cloudflared access ssh --hostname %h
   ```
   `ssh <ssh-хост>.necturn.com` открывает в браузере вход Cloudflare, затем оболочку `deploy`.

### 2.4. Исправления безопасности (И-6)

Ночные часы ниже и в 2.5 (бэкап 03:15, обновления 04:00, перезагрузка 04:30) — по поясу
сервера, а Ubuntu Server, которому пояс не выбрали при установке, живёт в UTC: обновление
Docker и перезагрузка пришлись бы на 09:00–09:30 по Алматы, при гостях. Сначала пояс
(`cron` перечитывает его только при перезапуске):

```bash
sudo timedatectl set-timezone Asia/Almaty && sudo systemctl restart cron
timedatectl | grep 'Time zone'                       # Asia/Almaty (+05, +0500)
```

```bash
sudo apt-get install -y unattended-upgrades
printf '%s\n' 'APT::Periodic::Update-Package-Lists "1";' 'APT::Periodic::Unattended-Upgrade "1";' \
  | sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null
apt-cache policy | grep -oE 'o=[^,]+' | sort -u     # имена источников: Ubuntu, Docker, cloudflared…
```

Сверх обновлений Ubuntu — источники Docker и Cloudflare (шаг 2.3) со значениями `o=` из вывода
выше и ночная перезагрузка, если обновилось ядро:

```bash
sudo tee /etc/apt/apt.conf.d/52-necturn >/dev/null <<'EOF'
Unattended-Upgrade::Origins-Pattern { "origin=<o= Docker>"; "origin=<o= cloudflared>"; };
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:30";
EOF
```

Прогон обновлений — в 04:00, после ночного бэкапа (03:15) и до утра гостей:

```bash
sudo mkdir -p /etc/systemd/system/apt-daily-upgrade.timer.d
printf '%s\n' '[Timer]' 'OnCalendar=' 'OnCalendar=*-*-* 04:00' 'RandomizedDelaySec=0' \
  | sudo tee /etc/systemd/system/apt-daily-upgrade.timer.d/necturn.conf >/dev/null
sudo systemctl daemon-reload
sudo unattended-upgrade --dry-run --debug 2>&1 | grep -iE 'allowed origins|docker|cloudflare' | head
```

Обновление Docker перезапускает контейнеры — полминуты простоя ночью, встают они сами
(`restart: unless-stopped`). Образы стека этим путём не обновляются: исправление в зависимостях
образа или в образах compose-файла едет в отель выпуском починки не позже 14 дней от даты
исправления у производителя ([pilot-copy.md](pilot-copy.md), «Выпуск в отель»). Раз в неделю —
открытые уведомления Dependabot:
`gh api 'repos/dikatapulta/HospitalityAIPlatform/dependabot/alerts?state=open' --jq '.[] | [.security_advisory.severity, .dependency.package.name, .security_advisory.published_at] | @tsv'`.

### 2.5. Стек на проверочном туннеле

До переезда сервер работает со своей пустой базой и временным адресом: так меры проверяются
живыми (часть 3), а деплой без туннеля не проходит ([deploy.md](deploy.md), часть D).

На Mac — своя пара age сервера отеля (публичная половина печатается строкой `Public key: age1…`;
приватный файл — сразу в менеджер паролей), временный туннель и `.env` копии:

```bash
age-keygen -o ~/.config/age/hotel-server.key
cloudflared tunnel create hospitality-hotel-test      # печатает id, кладёт ~/.cloudflared/<id>.json
cloudflared tunnel route dns hospitality-hotel-test <проверочный-хост>.necturn.com
scp deploy@<IP-копии>:/home/deploy/hospitality-pilot/.env /tmp/pilot.env
scp /tmp/pilot.env <ssh-хост>.necturn.com:/home/deploy/hospitality-pilot/.env && rm /tmp/pilot.env
```

На сервере, под `deploy`, в `/home/deploy/hospitality-pilot`:

1. `chmod 600 .env`, и в нём: `PUBLIC_BASE_URL=https://<проверочный-хост>.necturn.com`,
   `BACKUP_AGE_RECIPIENT=<age1… новой пары>`, `SENTRY_ENVIRONMENT=hotel-test` (алерты этого
   сервера не спутать с копией); строки `ALERT_HEARTBEAT_URL` и
   `ALERT_OFFSITE_BACKUP_MAX_AGE_HOURS` удалить — их возвращает день переезда (4.2, п. 5 и 7).
   Строку `CLOUDFLARED_CREDS_FILE` не трогать: по её пути — JSON временного туннеля с Mac, права
   644 ([deploy.md](deploy.md), A4b).
2. `cloudflared/config.yml` — как у staging
   ([ops/deploy/cloudflared/config.yml](../../ops/deploy/cloudflared/config.yml)), с id временного
   туннеля в `tunnel:` и `<проверочный-хост>.necturn.com` в `hostname:`; первым правилом под
   `ingress:` — правило пути `/metrics` из [pilot-copy.md](pilot-copy.md) («Руки основателя до
   обновления») с `<проверочный-хост>.necturn.com` в `hostname:`, без перезапуска — стек поднимет
   шаг 3. Путь закрывает и само приложение (#1447): правило — первая стена, приложение — вторая.
3. Файлы и образ — того коммита, что стоит у копии (он в строке `APP_IMAGE` её `.env`):
   ```bash
   SHA="$(grep '^APP_IMAGE=' .env | sed 's/.*://')"
   src="https://raw.githubusercontent.com/dikatapulta/HospitalityAIPlatform/$SHA"
   curl -fsS "$src/ops/deploy/deploy.sh" -o deploy.sh && curl -fsS "$src/ops/backup/backup.sh" -o backup.sh &&
     curl -fsS "$src/ops/deploy/docker-compose.staging.yml" -o docker-compose.staging.yml &&
     chmod +x deploy.sh backup.sh && ./deploy.sh "ghcr.io/dikatapulta/hospitality-app:$SHA"
   ```
   Снаружи: `curl -s -o /dev/null -w '%{http_code}\n' https://<проверочный-хост>.necturn.com/health/ready` → `200`,
   тем же заходом `…/metrics` → `404`.
4. Бэкап (И-5) — строка cron копии ([pilot-copy.md](pilot-copy.md), «Ночной бэкап») со сроком 12:
   `find -mtime +14` округляет вниз, и при умолчании дамп живёт 15 суток при обещанных 14 (#394).
   ```bash
   (crontab -l 2>/dev/null; echo '15 3 * * * BACKUP_RETENTION_DAYS=12 COMPOSE_FILE=/home/deploy/hospitality-pilot/docker-compose.staging.yml ENV_FILE=/home/deploy/hospitality-pilot/.env BACKUP_DIR=/home/deploy/hospitality-pilot/backups /home/deploy/hospitality-pilot/backup.sh >> /home/deploy/hospitality-pilot/backups/backup.log 2>&1') | crontab -
   ```
   Наутро в конце `backups/backup.log` — строка `OK: бэкап создан…`. Час cron — по поясу
   сервера (`timedatectl`).
5. Сигнал зеркала (ERR-OPS-026, #1473) — пока данных нет. Алертер видит массивы хоста:
   ```bash
   docker compose -f docker-compose.staging.yml --env-file .env exec -T alerter sh -c 'echo "$ALERT_RAID_MDSTAT_PATH"; cat /proc/mdstat'
   ```
   Первая строка `/proc/mdstat`, дальше `md0` и `md1` с `[2/2] [UU]`. Первая строка пустая —
   коммит копии старше линии: проверка — после обновления копии. Затем учебный отказ на `md0`
   (`/boot`, 2 ГБ — восстановление за секунды); `<раздел>` — второй из строки `md0` в
   `cat /proc/mdstat` (например, `sdb2`):
   ```bash
   sudo mdadm /dev/md0 --fail /dev/<раздел>
   ```
   За две минуты в чате алертов — «🔴 [hotel-test] ERR-OPS-026: диск сервера выпал из
   зеркала». Вернуть: `sudo mdadm /dev/md0 --remove /dev/<раздел> && sudo mdadm /dev/md0 --add /dev/<раздел>`;
   `cat /proc/mdstat` — снова `[UU]`, в чате — «✅ … зеркало дисков сервера снова полное».
   Алерта нет — сказать окну до переезда: отказ диска прошёл бы молча.

## 3. Приёмка мер Исполнителя (акт, п. 4.9.4)

Проверяет IT-специалист отеля на сервере, под своей учётной записью, и подписывает акт по форме
приложения 3; основатель рядом. Замечание называет меру, устраняется в 10 рабочих дней. Повторно —
после переноса на другой сервер и по запросу отеля, не чаще раза в квартал. Сначала:

```bash
cd /home/deploy/hospitality-pilot
dc() { sudo docker compose -f docker-compose.staging.yml --env-file .env "$@"; }
sql() { dc exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At'; }
```

| Мера | Команда | Ожидается |
|---|---|---|
| И-1 изоляция данных отеля (RLS) | `printf '%s\n' "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped WHERE n.nspname = 'public' AND c.relkind IN ('r','p') AND c.relname NOT IN ('tenant_memberships', 'staff_invites') AND NOT (c.relrowsecurity AND c.relforcerowsecurity);" "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = 'hospitality_app';" \| sql` | `0` — у каждой таблицы с `tenant_id` политика включена и обязательна (две названные в запросе без неё намеренно — [ADR-008](../adr/ADR-008-identity-and-access.md) §6); `f` — роль приложения политики не обходит |
| И-2 TLS, нет входящих портов | `sudo ss -tlnH \| awk '{print $4}' \| grep -vE '^(127\.\|\[::1\])'`; `sudo docker ps --format '{{.Names}} {{.Ports}}' \| grep -E '0\.0\.0\.0\|\[::\]\|:::'`; с любого компьютера — `curl -sI https://<проверочный-хост>.necturn.com/health/ready \| head -1` (после переезда — `<адрес-отеля>`) | только `0.0.0.0:22` и `[::]:22` (SSH для сети отеля); второе — пусто; `HTTP/2 200` по https. В роутере отеля проброса портов на сервер нет |
| И-3 хеш паролей, лимит попыток | `echo "SELECT count(*) FROM user_identities WHERE kind = 'password' AND secret_hash NOT LIKE '\$argon2id\$%';" \| sql`; `dc exec -T app python -c "from hospitality.shared.config import get_settings as g; s = g(); print(s.staff_login_rate_limit_attempts, s.guest_code_verify_rate_limit_attempts)"` | `0` — открытых паролей нет; два числа больше нуля (по умолчанию `10 10`), сверх них — «Слишком много неудачных попыток входа…» (ERR-AUTH-006, [errors.md](errors.md)) |
| И-4 тексты не в журналах, записки зашифрованы | `echo "SELECT table_name \|\| '.' \|\| column_name FROM information_schema.columns WHERE table_name IN ('memos', 'memo_signature_samples') AND data_type = 'bytea' ORDER BY 1;" \| sql`; `sudo grep -c '^FILE_ENCRYPTION_KEY=.' .env`; `dc logs --since 24h app worker \| tail -20` | колонки текста и подписи — только `…_ciphertext`; `1` — ключ шифрования задан; в журналах — события, id и коды, без текстов сообщений |
| И-5 бэкапы | `sudo crontab -u deploy -l \| grep -c 'BACKUP_RETENTION_DAYS=12 .*backup.sh'`; `ls -l --time-style=+%F backups/ \| tail -4`; `sudo find backups -maxdepth 1 \( -name '*.dump' -o -name '*.files.tar' \) \| wc -l`; `sudo grep -rIlE 'AGE-SECRET-KEY-1[0-9A-Z]{50,}' /home /root /etc /opt 2>/dev/null` | `1`; файлы `*.age` за каждую ночь и `pre-migrate-*` перед обновлением, не старше 13 суток; `0` — открытых копий нет; пусто — ключа расшифровки на сервере нет |
| И-6 исправления безопасности | `apt-config dump \| grep -E 'Periodic::Unattended-Upgrade\|Automatic-Reboot '`; `sudo tail -5 /var/log/unattended-upgrades/unattended-upgrades.log`; `systemctl list-timers apt-daily-upgrade.timer`; `timedatectl \| grep 'Time zone'` | `"1"` и `"true"`; прогоны за последние дни; следующий прогон — в 04:00; `Asia/Almaty (+05, +0500)` — ночь по Алматы, не по UTC |
| И-7 вход только по ключу | с компьютера IT-специалиста: `ssh -o PubkeyAuthentication=no -o PreferredAuthentications=password,keyboard-interactive <учётка-отеля>@<IP>`; на сервере: `sudo sshd -T \| grep -E '^(passwordauthentication\|kbdinteractiveauthentication\|permitrootlogin) '` | `Permission denied (publickey)`; все три — `no` |
| И-8 журнал входа и команд | `sudo auditctl -s \| grep enabled`; `sudo ausearch -m USER_LOGIN,USER_START -i -ts today \| tail -4`; `sudo ausearch -k admin-cmd -ts recent --format text \| tail -5` (без `-i`: с `--format` он не сочетается) | `enabled 2`; свой вход (`acct=<учётка-отеля>`, `res=success`); только что выполненные команды, с учётной записью входа |
| И-9 сигнал об остановке | `dc ps alerter`; `sudo grep -cE '^(TELEGRAM_ALERT_CHAT_ID\|ALERT_HEARTBEAT_URL)=.' .env` | `Up`; `1` — адрес сигналов задан, `2` — задан и пульс алертера (на 23.12.2026 не задан, [alerts.md](alerts.md), «Сторож сторожа»); после переезда (4.2 п. 6) основатель показывает проверку UptimeRobot `app (гости)`, а при `2` — и healthchecks.io `alerter pilot`; до переезда обе проверки смотрят на копию |
| И-10 секреты только на сервере | `sudo stat -c '%a %U %n' .env "$(sudo grep '^CLOUDFLARED_CREDS_FILE=' .env \| cut -d= -f2-)"`; `dc exec -T app sh -c 'grep -rIlE "sk-(ant\|proj)-[A-Za-z0-9_-]{40,}\|AGE-SECRET-KEY-1[0-9A-Z]{50,}" /app/src \| head -1'` | `600 deploy …/.env`, `644 deploy …json`; пусто — в коде Программы ключей нет |
| И-11 доступ Исполнителя | `getent group sudo docker`; `awk -F: '$3 >= 1000 && $7 !~ /(nologin\|false)$/ {print $1}' /etc/passwd` | в `sudo` — `deploy` и `<учётка-отеля>`, в `docker` — `deploy`; людей-учётных записей только две. Открытие записок Исполнителем видно в журнале И-8 |

## 4. День переезда

### 4.1. Заранее

- **Уведомление отелю** (п. 4.3.2) — в переписке по п. 7.1: дата и час размещения базы на сервере
  отеля; что на это время (до получаса) гостевой чат не отвечает; что сведения, внесённые при
  проверке, переносятся и в 5 рабочих дней удаляются с прежнего сервера вместе с резервными
  копиями, о чём придёт письмо.
- Акт приёмки (часть 3) подписан.
- **Имена серверов** — `hostname` на сервере отеля и на staging-сервере, оба — в
  `hotel-server.md.local`. Каталог и проект compose у копии и сервера отеля одни и те же, и
  стирающие команды 4.2 п. 1 и 4.3 п. 1 начинаются сверкой имени: набранные не в том
  терминале, они стёрли бы живую базу.
- У сервера отеля и копии один образ: `grep '^APP_IMAGE=' .env` в обоих каталогах. Копию с тех
  пор обновляли — на сервере отеля шаг 2.5, п. 3, целиком, но первой строкой
  `SHA=<sha из строки APP_IMAGE копии>`: так вместе с образом приходят `deploy.sh`, `backup.sh`
  и compose-файл того же коммита. Один `./deploy.sh` новым образом поднял бы его со старым
  compose-файлом.
- Сигнал зеркала проверен: учебный отказ шага 2.5, п. 5 дал 🔴 и ✅ ERR-OPS-026.
- **Тексты без «Hetzner, Германия»** — PR готов черновиком: политика §6, согласие гостя, шаблон
  договора и уведомление работникам (преамбула [privacy-policy.md](../legal/privacy-policy.md)).
- Тихий час: днём между выездом и заездом.

### 4.2. Перенос

Креды туннеля `hospitality-pilot` работают на одном сервере за раз: два `cloudflared` с ними —
реплики одного туннеля, и гости попадали бы то в старую базу, то в новую. Поэтому сервер отеля
получает их последним, когда копия уже не принимает запросы. Команды на сервере отеля — под
`deploy` в `/home/deploy/hospitality-pilot`; `dc` — как в части 3, но без `sudo`.

1. **Сервер отеля — чистая база.**
   ```bash
   [ "$(hostname)" = '<имя-сервера-отеля>' ] && echo 'сервер отеля' && dc down &&
     docker volume rm hospitality-pilot_db_data hospitality-pilot_files_data
   ```
   Нет строки «сервер отеля» — терминал не тот, ничего не стёрто: дальше не идти. Затем
   `dc up -d --wait db` и роль приложения — шаг 3 случая А [restore.md](restore.md) (в дамп она
   не входит). Удаляются только проверочные данные этого сервера.
2. **Копия — стоп приёма.** На staging-сервере, в каталоге копии:
   `docker compose -f docker-compose.staging.yml --env-file .env stop cloudflared app worker alerter`.
   С этого шага до п. 5 гостевой адрес не отвечает. Алертер — тоже: живой, он слал бы до
   удаления по 4.3 алерты с той же меткой «[pilot]», что сервер отеля, и пинговал бы тот же
   `ALERT_HEARTBEAT_URL` — смерть алертера сервера отеля проверка `alerter pilot` не заметила
   бы. Откат (`up -d` ниже) поднимет и его.
3. **Копия — свежий бэкап**: строка cron из «[Ночного бэкапа](pilot-copy.md#ночной-бэкап)» копии
   без расписания, руками. Ночной не годится: записанного после 03:15 в нём нет.
4. **Перенос** — с Mac, ключом копии (общим со staging): оба файла с меткой из п. 3 — `scp` в
   `backups/` репозитория, затем шаг 4 случая А [restore.md](restore.md) — дамп и том файлов,
   с хостом `<ssh-хост>.necturn.com` вместо `-i … deploy@<IP>` у `ssh` и каталогом
   `/home/deploy/hospitality-pilot`.
5. **`.env` и туннель копии — на сервер отеля.** Секреты в `.env` сервера — уже ключи копии (шаг
   2.5), поэтому файл не переносится, а правится: `PUBLIC_BASE_URL` — адрес копии,
   `SENTRY_ENVIRONMENT=pilot`, вернуть `ALERT_HEARTBEAT_URL`, если строка была у копии (порог
   `ALERT_OFFSITE_BACKUP_MAX_AGE_HOURS` вписывает п. 7, не раньше);
   `BACKUP_AGE_RECIPIENT` остаётся новой парой. `FILE_ENCRYPTION_KEY` остаётся
   ключом копии: с новым перенесённые записки, реквизиты АВР и файлы не прочитать
   ([restore.md](restore.md), «Устройство бэкапов»). С копии — `cloudflared/config.yml`
   и JSON по пути её `CLOUDFLARED_CREDS_FILE` (тем же путём, права 644). Прежние три файла — рядом,
   с окончанием `.hotel-test` (`.env.hotel-test` — права 600): они нужны откату, удаляет их 4.3, п. 4.
   `.env` копии мог измениться после 2.5 — сверка с Mac печатает только имена разошедшихся строк,
   без значений:
   ```bash
   envs() { ssh "$1" "grep -E '^[A-Z0-9_]+=' /home/deploy/hospitality-pilot/.env" | sort; }
   comm -3 <(envs deploy@<IP-копии>) <(envs <ssh-хост>.necturn.com) | tr -d '\t' | sed 's/=.*//' | sort -u
   ```
   Норма — `BACKUP_AGE_RECIPIENT` и, если был у копии, `ALERT_OFFSITE_BACKUP_MAX_AGE_HOURS`; другое
   имя — перенести значение строки с копии. Затем
   `./deploy.sh "$(grep '^APP_IMAGE=' .env | cut -d= -f2-)"`: снимок новым ключом, миграции —
   пустой проход, подъём, проверка туннеля.
6. **Проверка.** `curl -s -o /dev/null -w '%{http_code}\n' https://<адрес-отеля>/health/ready`
   → `200`, тем же заходом `…/metrics` → `404`; вход в `<адрес-отеля>/staff` и последнее заселение, сделанное до п. 2;
   `dc exec alerter env | grep SENTRY_ENVIRONMENT` → `pilot`.
7. **Копии вне сервера** (п. 4.3.4) — агент на Mac смотрит на сервер отеля. Сначала на сервере
   отеля — бэкап руками строкой его cron (шаг 2.5, п. 4): иначе свежайший ночной дамп там — ещё
   проверочной базы. Строки порога `ALERT_OFFSITE_BACKUP_MAX_AGE_HOURS` в `.env` нет — вписать её
   после первого забора: раньше алерт ERR-OPS-023 сработал бы на отсутствие метки. Ключ агента без
   пароля: `ssh-keygen -t ed25519 -N '' -f ~/.ssh/hotel-backup -C necturn-backup-agent`, его
   `.pub` — строкой в `/home/deploy/.ssh/authorized_keys`, с `from="127.0.0.1,::1",restrict ` перед
   ним: ключ без пароля действует только через туннель. Service token — файлом
   `~/.config/necturn/hotel-backup.env` (права 600), строки `TUNNEL_SERVICE_TOKEN_ID=` и
   `TUNNEL_SERVICE_TOKEN_SECRET=`: в аргументах команды секрет был бы виден в списке процессов.
   Рядом — `hotel-backup-proxy.sh` (права 700):
   ```bash
   #!/bin/bash
   set -a; . "$HOME/.config/necturn/hotel-backup.env"; set +a
   exec /opt/homebrew/bin/cloudflared access ssh --hostname "$1"
   ```
   В `~/.ssh/config` (`HostKeyAlias` — имя, под которым ключ сервера уже есть в `known_hosts`):
   ```
   Host hotel-backup
     HostName <ssh-хост>.necturn.com
     User deploy
     IdentityFile ~/.ssh/hotel-backup
     IdentitiesOnly yes
     HostKeyAlias <IP>
     ProxyCommand ~/.config/necturn/hotel-backup-proxy.sh %h
   ```
   `403` вместо входа — токен верный, а политики Service Auth с ним в приложении нет; `401` — неверен
   сам токен.
   Затем `STAGING_HOST=hotel-backup STAGING_SSH_KEY=~/.ssh/hotel-backup BACKUP_AGE_KEY=~/.config/age/hotel-server.key make backup-fetch-pilot`
   — агент запоминает эти три значения ([pilot-copy.md](pilot-copy.md), «Копия вне сервера»).
   Дальше `make backup-fetch-pilot` — только с ними: без них агент снова смотрел бы на staging.
   Пока этот пункт не сделан, копии вне сервера нет — забирать руками, команда — там же.
   Машина с `~/necturn-pilot-backups` из РК не вывозится (ADR-006, редакция 04.12, п. 7).
8. **Тексты.** Merge PR текстов, метка починки и обновление копии уже на сервере отеля —
   [pilot-copy.md](pilot-copy.md), «Выпуск в отель» и «Обновить копию», с
   `ssh <ssh-хост>.necturn.com` вместо `ssh deploy@<IP>`. Тем же днём — PR: «Что это и где
   живёт» и «Известные отличия» в pilot-copy.md, раздел 2а [secrets.md](secrets.md).
9. **Учебное восстановление — утром после первой ночи, до шага 4.3** (слово основателя 22.12.2026).
   Агент (п. 7) проверяет только, что дамп открывается новым ключом age; что из него собирается
   целая база, а архив файлов читается до конца, видно лишь здесь — а после 4.3 прежней копии уже
   нет. Ночной дамп разворачивается в отдельной базе в памяти сервера: рабочую базу эти команды
   только читают, открытые данные на диск не пишут. На сервере отеля:
   ```bash
   docker run -d --rm --name rehearsal-db --network none --tmpfs /var/lib/postgresql/data \
     -e POSTGRES_USER="$(grep '^POSTGRES_USER=' .env | cut -d= -f2-)" -e POSTGRES_DB=rehearsal \
     -e POSTGRES_HOST_AUTH_METHOD=trust pgvector/pgvector:pg16
   until docker exec rehearsal-db pg_isready -q -h 127.0.0.1; do sleep 1; done
   rehearsal() { docker exec -i rehearsal-db sh -c 'psql -U "$POSTGRES_USER" -d rehearsal -At'; }
   echo 'CREATE ROLE hospitality_app NOLOGIN;' | rehearsal
   ```
   На Mac — свежий ночной дамп агент (п. 7) уже забрал. Метка в имени — по UTC: бэкап в 03:15 по
   Алматы — это `T2215…Z` вчерашней даты; дата старше — сначала разобраться с агентом. П. 7 ещё не
   сделан — забрать руками ([pilot-copy.md](pilot-copy.md), «Копия вне сервера») и дальше в том же окне,
   без строки `F=` ниже: `F` уже задана там, а последним по имени стоит дамп прежнего сервера:
   ```bash
   F="$(ls -1 ~/necturn-pilot-backups/hospitality-*.dump.age | tail -1)"; echo "$F"
   age -d -i ~/.config/age/hotel-server.key "$F" | ssh <ssh-хост>.necturn.com \
     "docker exec -i rehearsal-db sh -c 'pg_restore -U \$POSTGRES_USER -d rehearsal --no-owner --exit-on-error'" &&
     echo '✔ дамп открылся и восстановлен'
   age -d -i ~/.config/age/hotel-server.key "${F%.dump.age}.files.tar.age" | tar -tf - | grep -vc '/$'
   ```
   Снова на сервере, в том же окне, — сверка с рабочей базой (`sql` — как в части 3):
   ```bash
   Q="$(for t in tenants stays messages service_requests memos uploaded_files; do echo "SELECT '$t', count(*) FROM $t;"; done)"
   echo "$Q" | rehearsal; echo '--- рабочая'; echo "$Q" | sql
   dc exec -T app find /var/lib/hospitality/files -type f | wc -l
   docker stop rehearsal-db        # база в памяти исчезает вместе с контейнером
   ```
   Норма: строка с `✔`; числа двух списков совпадают или расходятся на записанное и удалённое по
   сроку после 03:15; файлов в архиве столько же, сколько на сервере, с той же поправкой.
   `no identity matched` — дамп закрыт не этим ключом. Галочки нет или числа не сходятся — шаг 4.3
   не делать, сказать окну: прежняя копия пока единственная проверенная. Итог — строкой в журнал
   [restore.md](restore.md): дата, длительность, сошлось ли, без данных отеля.

**Откат до шага 4.3.** Записанное на сервере отеля после п. 5 при этом не вернётся.

1. **Копия — адрес отеля в её файлах**, до запуска. Она остановлена раньше, чем у отеля появился свой
   адрес (24.12.2026, [pilot-copy.md](pilot-copy.md#адрес-отеля)), и без этой правки `<адрес-отеля>`
   отвечал бы `404`, а `app.necturn.com` перенаправлял бы туда же: база и приложение подняты, а кабинет
   и чат гостя не открываются. В `cloudflared/config.yml` копии — первыми под `ingress:`, правила
   `app.necturn.com` ниже оставить (на него ещё приходят отчёт PMS и отправка форм):
   ```yaml
     - hostname: <адрес-отеля>
       path: ^/metrics$
       service: http_status:404
     - hostname: <адрес-отеля>
       service: http://app:8000
   ```
   В её `.env` строку `PUBLIC_BASE_URL` заменить на `PUBLIC_BASE_URL=https://<адрес-отеля>`.
2. **Сервер отеля — туннель отпустить:** `dc stop cloudflared` и вернуть JSON и
   `cloudflared/config.yml` проверочного туннеля на место кредов `hospitality-pilot`: одного `stop` мало,
   первый же `up -d` или `./deploy.sh` поднял бы вторую реплику.
3. **Копия — запуск:** `docker compose -f docker-compose.staging.yml --env-file .env up -d`.
4. **Проверка снаружи:** `curl -s -o /dev/null -w '%{http_code}\n' https://<адрес-отеля>/health/ready`
   → `200`, тем же заходом `…/metrics` → `404`; вход в `<адрес-отеля>/staff`.

### 4.3. Удаление с прежнего сервера — не позже 5 рабочих дней (п. 4.3.2)

Только после учебного восстановления (4.2, п. 9): удалённое здесь не вернуть.

1. На staging-сервере, в каталоге копии:
   ```bash
   [ "$(hostname)" = '<имя-staging-сервера>' ] && echo 'staging-сервер' &&
     docker compose -f docker-compose.staging.yml --env-file .env down -v
   ```
   Нет строки «staging-сервер» — терминал не тот, дальше не идти: на сервере отеля эта команда
   стёрла бы базу отеля. Затем убрать строку cron копии (`crontab -e`) и удалить каталог
   `/home/deploy/hospitality-pilot` вместе с `backups/` и `logs/`. Staging не трогать.
2. **Остатки** — там же: на сервере не должно быть ничего с данными копии вне staging — ни её
   проекта compose `hospitality-pilot`, ни стендов репетиций восстановления (проекты
   `rehearsal…`, [restore.md](restore.md), журнал репетиций), ни дампов. На сервере живут и
   чужие для копии проекты — staging `hospitality` и прототипы демо (адреса — `DEMO_MENTOR_URL`,
   `DEMO_CODEX_URL` в `.env.example`) со своими контейнерами и томами: их не трогать, поэтому
   поиск — только по именам копии и репетиций.
   ```bash
   docker ps -a --format '{{.Label "com.docker.compose.project"}} {{.Names}}' | grep -E '^(hospitality-pilot|rehearsal)'
   docker volume ls -q | grep -E '^(hospitality-pilot|rehearsal)'
   ls -a /home/deploy
   find / -xdev \( -name '*.dump*' -o -name '*.files.tar*' \) -not -path '/opt/hospitality/backups/*' 2>/dev/null
   ```
   Ожидается: первые две — пусто; в `ls` нет `hospitality-pilot` и каталогов репетиций;
   `find` — пусто. Иначе — `docker rm -f <контейнер>` и `docker volume rm <том>` только для
   строк этих двух списков (сначала контейнеры: том, занятый контейнером, не удаляется),
   `rm -rf <каталог или файл>` и проверку заново. Письмо отелю (п. 5) — после чистой проверки.
3. В панели Hetzner — снимки и бэкапы сервера, если включены: удалить сделанные до п. 1.
4. На Mac — файлы прежнего ключа: перенесённые в `backups/` репозитория (шаг 4.2, п. 4) и
   скачанные агентом с прежнего сервера. По дате их не отличить — до 4.2 п. 7 агент забирал их и
   после переезда; команда печатает те, что ключом сервера отеля не открываются:
   ```bash
   for f in ~/necturn-pilot-backups/*.age; do age -d -i ~/.config/age/hotel-server.key "$f" >/dev/null 2>&1 || echo "$f"; done
   ```
   Временный туннель: `cloudflared tunnel delete hospitality-hotel-test` и его DNS-запись в
   панели Cloudflare. На сервере отеля — файлы проверочного туннеля, оставленные для отката (4.2,
   п. 5), в `.env.hotel-test` — вторая копия секретов:
   `find /home/deploy -name '*.hotel-test' -print -delete`, повтор — пусто.
5. Письмо отелю в переписке по п. 7.1: сведения проверки перенесены (дата) и удалены с прежнего
   сервера вместе с резервными копиями (дата).

### 4.4. Конверт — не позже 10 рабочих дней с даты размещения (п. 4.3.5)

Передать отелю под расписку (дата, подписи) запечатанным. Внутри:

- копия приватного ключа age сервера отеля: строка `AGE-SECRET-KEY-…` распечаткой и тот же файл
  на флешке;
- копия `FILE_ENCRYPTION_KEY` из `.env` сервера — строкой распечаткой и файлом на той же флешке.
  Ключ age открывает дамп и архив тома файлов, но записки, реквизиты АВР и сами файлы внутри
  зашифрованы ещё и этим ключом ([restore.md](restore.md), «Устройство бэкапов»): без него
  восстановленная база и файлы нечитаемы. Ключ свой у копии и чужих данных не открывает
  ([secrets.md](secrets.md), 2а);
- пароль диска сервера (2.0.8) — строкой распечаткой: без него не загрузится сервер, у которого TPM
  не отдал ключ (сброс fTPM, замена платы); восстановлению из бэкапа на новом сервере он не нужен;
- порядок доступа: на сервер — учётной записью отеля (у IT-специалиста уже есть, паролей учётных
  записей Исполнителя в конверте нет); копии — `/home/deploy/hospitality-pilot/backups/`, новая каждую
  ночь; расшифровка — `age -d -i <файл ключа> -o база.dump hospitality-<метка>.dump.age`, архив
  тома — так же, `hospitality-<метка>.files.tar.age`; восстановление — [restore.md](restore.md),
  случаи А и Б (репозиторий публичный): с `.env` этого сервера, а сервер потерян — новый `.env`
  с `FILE_ENCRYPTION_KEY` из конверта, не с новым ключом;
- что в конверт не входит: домен `necturn.com`, туннели и учётные записи у получателей
  оформлены на Исполнителя (п. 8.4); адрес `<адрес-отеля>` работает, пока домен оплачен, —
  дата продления строкой.

Сменился ключ age, `FILE_ENCRYPTION_KEY`, пароль диска или порядок доступа — новый конверт, прежний
возвращается.
