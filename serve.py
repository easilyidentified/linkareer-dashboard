"""대시보드용 로컬 서버.

file:// 로 dashboard.html 을 열면 CORS 정책 때문에 data.json 을 읽지 못한다.
이 스크립트를 실행하면 브라우저가 자동으로 열린다.

  python serve.py            → http://localhost:8000/dashboard.html
  python serve.py 8080       → 포트 변경
"""

import http.server
import os
import socketserver
import sys
import threading
import webbrowser

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000


class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        # data.json 은 미리 만들어둔 .gz 를 대신 보낸다 (2MB → 0.4MB)
        if self.path.split("?")[0] == "/data.json" and os.path.exists("data.json.gz"):
            if "gzip" in self.headers.get("Accept-Encoding", ""):
                body = open("data.json.gz", "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
        super().do_GET()

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *a):
        pass  # 접속 로그는 지저분해서 끔


if __name__ == "__main__":
    if not os.path.exists("data.json"):
        sys.exit("data.json 이 없습니다. 먼저 `python build.py` 를 실행하세요.")
    url = f"http://localhost:{PORT}/dashboard.html"
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("127.0.0.1", PORT), Handler) as httpd:
        print(f"대시보드: {url}")
        print("종료하려면 Ctrl+C")
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n종료")
