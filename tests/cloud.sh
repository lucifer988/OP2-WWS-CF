#!/usr/bin/env bash
set -euo pipefail
source lib/platform.sh
source lib/cloudflare.sh
source lib/direct.sh
D=$1
AUTH=$D/auth
TMP=$D/tmp
CUR=$D/current
ZONE=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
echo '{"token":"fixture_token_for_tests_only","zone":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}' > "$AUTH"
curl() {
    [[ $* != *fixture_token* ]] || exit 1
    grep -q 'Authorization: Bearer fixture_token' || exit 1
    if [[ $* == *http-failure* ]]; then
        echo '{"success":true,"result":{}}'
        echo 503
        return 0
    fi
    if [[ $* == *bad-case* ]]; then
        echo '{"success":false,"errors":[{"code":6003}]}'
    else
        echo '{"success":true,"result":{"status":"active","name":"example.com"}}'
    fi
    echo 200
}
zone_guard vpn.example.com
if cf_api GET http-failure 2>/dev/null; then exit 1; fi
if cf_api GET bad-case 2>/dev/null; then exit 1; fi
if (zone_guard outside.invalid) 2>/dev/null; then exit 1; fi
cf_api() {
    echo "$1 $2" >> "$TMP/requests"
    case "$1:$2" in
        GET:zones/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa) echo '{"status":"active","name":"example.com"}' ;;
        GET:*dns_records*) cat "$TMP/current-dns" ;;
        POST:*dns_records) jq -e '.content=="1.2.3.4" and .proxied and .type=="A"' "$3" >/dev/null
            jq '.id="new"' "$3"
            jq '[.]' "$3" > "$TMP/current-dns" ;;
        GET:*settings/ssl) cat "$TMP/ssl" ;;
        GET:*settings/websockets) echo '{"value":"off"}' ;;
        PATCH:*settings/ssl) cp "$3" "$TMP/ssl"; cat "$3" ;;
        *) exit 1 ;;
    esac
}
echo '[]' > "$TMP/current-dns"
ensure_dns vpn.example.com 1.2.3.4
echo '[{"type":"A","name":"vpn.example.com","content":"1.2.3.4","proxied":true}]' > "$TMP/current-dns"
ensure_dns vpn.example.com 1.2.3.4
if (ensure_dns vpn.example.com 1.2.3.5) 2>/dev/null; then exit 1; fi
[[ $(grep -c '^POST ' "$TMP/requests") == 1 ]]
echo '{"value":"full"}' > "$TMP/ssl"
if (provision_zone vpn.example.com 1.2.3.5 <<< YES) 2>/dev/null; then exit 1; fi
if (provision_zone vpn.example.com 1.2.3.4 <<< $'YES\nNO') 2>/dev/null; then exit 1; fi
if grep -q '^PATCH ' "$TMP/requests"; then exit 1; fi
plan_setting ssl full strict <<< YES
apply_setting ssl full strict
apply_setting ssl origin_pull strict
if grep -q fixture_token "$D/cloud-changes.jsonl"; then exit 1; fi
[[ $(grep -c '^PATCH ' "$TMP/requests") == 1 ]]
echo 'PASS simulated Cloudflare API auth, DNS idempotence, conflict, zone confirmation'

# Offline CA fixture. Only the transport and CA download are replaced.
source lib/config.sh
NEXT=$D/issued
mkdir "$NEXT"
cp "$D/server/profile.json" "$NEXT/profile.json"
openssl req -new -x509 -newkey rsa:2048 -nodes -subj /CN=TestingCA -days 60 \
    -keyout "$TMP/ca.key" -out "$TMP/ca.pem" 2>/dev/null
download() { cp "$TMP/ca.pem" "$2"; }
verify_file() { cmp "$1" "$TMP/ca.pem"; }
cf_api() {
    if [[ $1 == GET ]]; then echo '{"status":"active","name":"example.com"}'; return; fi
    [[ $1 == POST && $2 == certificates ]]
    jq -er 'select(.request_type=="origin-rsa" and .requested_validity==365 and
        .hostnames==["vpn.example.com"])|.csr' "$3" > "$TMP/test.csr"
    echo 'subjectAltName=DNS:vpn.example.com' > "$TMP/ext"
    openssl x509 -req -in "$TMP/test.csr" -CA "$TMP/ca.pem" -CAkey "$TMP/ca.key" \
        -CAcreateserial -days 33 -extfile "$TMP/ext" -out "$TMP/leaf" 2>/dev/null
    jq -n --rawfile cert "$TMP/leaf" '{certificate:$cert,id:"test"}'
}
issue_cert
[[ $(cat "$NEXT/origin.id") == test ]]
cp "$TMP/ca.key" "$NEXT/origin.key"
if (check_certificate "$NEXT" vpn.example.com) >/dev/null 2>&1; then exit 1; fi
echo 'PASS offline CSR, simulated issuance and mismatched key rejection'
