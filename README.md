# Open Home 24 — видеонаблюдение жилого дома: запись 24/7, просмотр, архив

Комплект для самостоятельного видеонаблюдения через портал управляющей компании:
**камеры → OrangePi (буфер на SD-карте, ~1.5 суток) → NAS по SMB (безлимитный склад) → веб-плеер в LAN без аутентификации**.

```
 камеры портала (HLS, live-токены в URL)
   ├─ запись systemd/ffmpeg → /srv/cams/video (microSD, квота-ротация)
   ├─ oh24-offload.timer → копия закрытых сегментов на NAS (OH24_SMB_*)
   ├─ oh24-viewer (порт OH24_VIEWER_PORT) — live идёт с CDN напрямую, мимо Pi
   └─ oh24.py — скачивание платформенного архива (хранится 3 дня!) по запросу
```

## Быстрый старт
1. `cp .env.example .env` и заполнить: id дома (`OH24_COMPANY_ITEM`), адрес-подпись, адреса Pi/NAS, учётку SMB.
2. `cp cameras.example.json cameras.local.json` — не нужно, если есть вход в портал:
   `./oh24.py cameras --refresh` создаст `cameras.local.json` сам (нужна куки-сессия, см. ниже).
3. Зависимость плеера: `scripts/fetch_hls.sh` (hls.js не хранится в git).
4. Обновление реестра для записи: `python3 -` (генератор) или вручную в `recorder.cameras.local.list`
   (`OK|ID|Имя|URL`, шаблон — `recorder.cameras.example.list`).

## Развёртывание на OrangePi (systemd)
```bash
source .env
ssh $OH24_PI_HOST 'sudo mkdir -p /srv/cams && sudo chown $USER /srv/cams'
scp pi/record2.sh pi/clean.sh pi/offload.sh pi/viewer.py recorder.cameras.local.list $OH24_PI_HOST:/tmp/
ssh $OH24_PI_HOST 'mv /tmp/{record2.sh,clean.sh,offload.sh,viewer.py} /srv/cams/ && mv /tmp/recorder.cameras.local.list /srv/cams/cameras.list && chmod +x /srv/cams/*.sh'
scp pi/hls.min.js $OH24_PI_HOST:/srv/cams/
# учётка SMB живёт ТОЛЬКО на Pi: /etc/oh24/smb.cred (600) — создаётся из .env:
ssh $OH24_PI_HOST "printf 'username=%s\npassword=%s\n' \"$OH24_SMB_USER\" \"$OH24_SMB_PASS\" | sudo tee /etc/oh24/smb.cred >/dev/null && sudo chmod 600 /etc/oh24/smb.cred"
# fstab (шара NAS, точки монтирования создаются автоматически systemd):
echo "//$OH24_SMB_HOST/$OH24_SMB_SHARE /srv/cams/backup cifs credentials=/etc/oh24/smb.cred,uid=1000,gid=1000,file_mode=0664,dir_mode=0775,iocharset=utf8,_netdev,noauto,x-systemd.automount,x-systemd.mount-timeout=30 0 0" | ssh $OH24_PI_HOST sudo tee -a /etc/fstab
# подпись в шапке плеера (персональная, на Pi, не в git):
grep '^OH24_HOME_LABEL=' .env | ssh $OH24_PI_HOST 'cat > /srv/cams/viewer.env'
scp pi/oh24-*.service pi/oh24-*.timer pi/oh24-rec@.service $OH24_PI_HOST:/tmp/
ssh $OH24_PI_HOST 'sudo mv /tmp/oh24-* /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now oh24-clean.timer oh24-offload.timer oh24-viewer'
# камеры на запись:
ssh $OH24_PI_HOST 'sudo systemctl enable --now oh24-rec@<ID> ...'
```

## Плеер
`http://$OH24_PI_IP:$OH24_VIEWER_PORT` — без аутентификации (только LAN!).
Live — браузер тянет напрямую с CDN портала; архив — сегменты с SD-карты (буфер),
старше буфера — папками на NAS: `\\$OH24_SMB_HOST\$OH24_SMB_SHARE\oh24-cams\ГГГГ-ММ-ДД\`.

## Обновление куки портала
Сессия в портале живёт ~10 часов. `oh24.py` при 401 сам тянет свежую куки из Chrome
с debug-портом (`OH24_CHROME_DEBUG`):
`google-chrome --user-data-dir=$HOME/oh24-profile --remote-debugging-port=9222`
(профиль-копия; основной профиль не меняется). Уже выданные токен-ссылки потоков
статичны — запись и плеер от куки не зависят.

## Безопасность
- Секреты только в `.env` и `*.local.*` (в `.gitignore`). Хук перед коммитом:
  `ln -sf ../../check_secrets.sh .git/hooks/pre-commit` или вручную `./check_secrets.sh`.
- Плеер не имеет доступа наружу из LAN и ничего не пишет; запись изолирована
  отдельными юнитами с `Nice=19`/`IOSchedulingClass=idle`.
- Ротация карты удаляет в первую очередь файлы, наличие которых подтверждено на NAS.
- Помня: записи мест общего пользования — только для личных целей безопасности.
