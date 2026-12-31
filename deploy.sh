#!/usr/bin/env bash
# 아이스브레이킹 배포 (다시 실행해도 안전함). 사용법: sudo bash deploy.sh
set -euo pipefail
DOMAIN=icebreaking.duckdns.org
SRC="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "sudo bash deploy.sh 로 실행해주세요"; exit 1; }
step(){ echo; echo "== $*"; }

step "1/4 파일 설치"
id icebreaking >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin icebreaking
install -d -m 755 /opt/icebreaking /var/www/icebreaking /var/www/icebreaking/img
install -m 644 "$SRC"/app/server.py "$SRC"/app/grid.json /opt/icebreaking/
install -m 644 "$SRC"/web/*.html "$SRC"/web/*.json /var/www/icebreaking/
install -m 644 "$SRC"/web/img/* /var/www/icebreaking/img/
install -d -m 755 /var/www/icebreaking/assets
install -m 644 "$SRC"/web/assets/* /var/www/icebreaking/assets/

step "2/4 API 키 파일"
install -d -m 700 /etc/icebreaking
if [ ! -f /etc/icebreaking/kma.env ]; then
  (umask 077; echo "KMA_KEY=" > /etc/icebreaking/kma.env)
fi
chmod 600 /etc/icebreaking/kma.env
for k in GEMINI_API_KEY KAKAO_JS_KEY; do
  grep -q "^$k=" /etc/icebreaking/kma.env && continue
  [ -z "$(tail -c1 /etc/icebreaking/kma.env)" ] || echo >> /etc/icebreaking/kma.env
  echo "$k=" >> /etc/icebreaking/kma.env
done
for k in KMA_KEY GEMINI_API_KEY KAKAO_JS_KEY; do
  if grep -Eq "^$k=.+" /etc/icebreaking/kma.env; then echo "$k: 들어 있어요"; else echo "$k: 비어 있어요 -> sudo vi /etc/icebreaking/kma.env"; fi
done

# 카카오맵 키 검사: 키는 화면에 찍지 않고, 카카오가 거절한 이유만 알려준다
MAP_KEY="$(grep '^KAKAO_JS_KEY=' /etc/icebreaking/kma.env | cut -d= -f2- | tr -d "\"' \r")"
if [ -n "$MAP_KEY" ]; then
  R="$(printf 'url = "%s?appkey=%s&libraries=services&autoload=false"\n' "${KAKAO_SDK_URL:-https://dapi.kakao.com/v2/maps/sdk.js}" "$MAP_KEY" | curl -s -m 10 -H "Referer: https://$DOMAIN/" -K - | head -c 400 || true)"
  case "$R" in
    *"appKeyType is"*)       echo "카카오맵: 키 종류가 틀렸어요. 플랫폼 키에서 'JavaScript 키'를 복사해 다시 넣어주세요 -> sudo vi /etc/icebreaking/kma.env" ;;
    *"domain mismatched"*)   echo "카카오맵: JavaScript 키의 'JavaScript SDK 도메인'에 https://$DOMAIN 을 등록해주세요" ;;
    *errorType*)             echo "카카오맵: 거절됨 -> $(printf '%s' "$R" | sed 's/.*"message":"\([^"]*\)".*/\1/' | sed "s/$MAP_KEY/(키)/g")" ;;
    *kakao*)                 echo "카카오맵: 정상이에요" ;;
    *)                       echo "카카오맵: 확인하지 못했어요 (응답 없음)" ;;
  esac
fi

step "3/4 백엔드 실행"
cat > /etc/systemd/system/icebreaking.service <<'U'
[Unit]
Description=Icebreaking backend
After=network-online.target
Wants=network-online.target

[Service]
User=icebreaking
StateDirectory=icebreaking
StateDirectoryMode=0700
EnvironmentFile=/etc/icebreaking/kma.env
ExecStart=/usr/bin/python3 /opt/icebreaking/server.py
Restart=always
RestartSec=2
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
U
systemctl daemon-reload
systemctl enable -q icebreaking
systemctl restart icebreaking
for _ in 1 2 3 4 5 6 7 8; do curl -fs http://127.0.0.1:8000/api/health >/dev/null && break; sleep 1; done
curl -fsS http://127.0.0.1:8000/api/health || { echo "백엔드가 안 켜졌어요:"; journalctl -u icebreaking -n 20 --no-pager; exit 1; }
echo

step "4/4 웹 주소 연결"
CONF=/etc/nginx/sites-available/default
BACKUP="$CONF.before-icebreaking"
[ -f "$BACKUP" ] || cp "$CONF" "$BACKUP"
OLD="$(mktemp)"; cp "$CONF" "$OLD"
LIVE=/etc/letsencrypt/live/$DOMAIN
body(){ cat <<N
    server_name $DOMAIN;
    root /var/www/icebreaking;
    index index.html;
    client_max_body_size 1m;
    gzip on;
    gzip_types application/json image/svg+xml;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;
    add_header X-Frame-Options SAMEORIGIN always;

    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_read_timeout 40s;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
    }
    location / {
        expires -1;
        try_files \$uri \$uri/ =404;
    }
}
N
}
if [ -f "$LIVE/fullchain.pem" ]; then
  { echo "server {"; echo "    listen 80 default_server;"; echo "    server_name $DOMAIN;"; echo "    location / { return 301 https://$DOMAIN\$request_uri; }"; echo "}"
    echo "server {"; echo "    listen 443 ssl default_server;"
    echo "    ssl_certificate $LIVE/fullchain.pem;"; echo "    ssl_certificate_key $LIVE/privkey.pem;"
    [ -f /etc/letsencrypt/options-ssl-nginx.conf ] && echo "    include /etc/letsencrypt/options-ssl-nginx.conf;"
    [ -f /etc/letsencrypt/ssl-dhparams.pem ] && echo "    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;"
    body; } > "$CONF"
else
  { echo "server {"; echo "    listen 80 default_server;"; body; } > "$CONF"
fi
ln -sf "$CONF" /etc/nginx/sites-enabled/default
if nginx -t; then systemctl reload nginx; rm -f "$OLD"; else cp "$OLD" "$CONF"; echo "웹 설정에 문제가 있어서 이전 설정으로 되돌렸어요"; exit 1; fi

echo
if [ -f "$LIVE/fullchain.pem" ]; then echo "완료: https://$DOMAIN"
else echo "HTTPS 인증서가 없어요. 이걸 실행해주세요: sudo certbot --nginx -d $DOMAIN"; fi
