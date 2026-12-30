#!/usr/bin/env bash
set -euo pipefail
source lib/platform.sh
source lib/guard.sh
source lib/service.sh
D=$1
for svc in opp2cf opp2cf-watch; do
    INIT=systemd
    [[ $(unit_path "$svc") == "/etc/systemd/system/$svc.service" ]]
    INIT=openrc
    [[ $(unit_path "$svc") == "/etc/init.d/$svc" ]]
done
python3 -I - <<'PY'
from configparser import ConfigParser
from pathlib import Path
for unit in Path("templates").glob("*.systemd"):
    parser = ConfigParser(interpolation=None, strict=True)
    parser.read(unit)
    cmd = parser["Service"]["ExecStart"]
    assert cmd in ("/opt/opp2cf/runner.sh", "/opt/opp2cf/watch.sh")
    assert Path(cmd).name in unit.with_suffix(".openrc").read_text()
    assert Path(Path(cmd).name).is_file()
    assert parser["Install"]["WantedBy"] == "multi-user.target"
PY
ss() { if [[ -f $D/busy ]]; then echo occupied; fi; }
touch "$D/busy"
if (free_port 11080) 2>/dev/null; then exit 1; fi
rm "$D/busy"
free_port 11080
echo 'PASS service definitions, busy port rejection'
