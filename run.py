"""스케줄러가 호출하는 진입점. collect.py 실행 후 build.py 로 data.json 을 갱신한다.

  python run.py watch    15분마다  — 신규 감지
  python run.py sweep    3시간마다 — 누락 복구 (PENDING→OPEN 전환분)
  python run.py daily    일 1회    — 마감 처리 + 메타 갱신
"""

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

# pythonw 로 돌면 stdout 이 None 이다. 콘솔에서 돌 때만 utf-8 로 맞춘다.
if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

MODES = {"watch": "--watch", "sweep": "--sweep", "daily": "--refresh"}
KST = timezone(timedelta(hours=9))
LOG = "run.log"


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in MODES:
        sys.exit(f"사용법: python run.py [{'|'.join(MODES)}]")
    mode = sys.argv[1]

    # 자식도 utf-8 로 내보내게 강제한다. 이걸 안 하면 자식은 cp949 로 쓰고
    # 부모는 utf-8 로 읽어 한글이 깨지거나 자식이 그대로 죽는다.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    lines = [f"\n===== {datetime.now(KST):%Y-%m-%d %H:%M:%S}  run.py {mode} ====="]
    for step in ([sys.executable, "collect.py", MODES[mode]],
                 [sys.executable, "build.py"]):
        r = subprocess.run(step, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env)
        out = (r.stdout or "") + (r.stderr or "")
        lines.append(out.rstrip())
        print(out, end="")
        if r.returncode != 0:
            # 수집이 실패해도 이전 data.json 은 그대로 남아 대시보드는 계속 동작한다
            lines.append(f"!! {step[1]} 실패 (exit {r.returncode}) — 중단")
            break

    # utf-8-sig: BOM 을 붙여야 메모장과 PowerShell 5.1 이 한글을 제대로 읽는다
    with open(LOG, "a", encoding="utf-8-sig") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
