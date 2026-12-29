"""One interactive manual change through the running CDT admin service."""
import argparse
import datetime as dt
import getpass
import html
import http.client
import ipaddress
import json
import re
import sqlite3
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path('/var/lib/cdt-hub')


def limit_reason(db, key, now):
    zone = dt.timezone(dt.timedelta(hours=8))
    today = dt.datetime.fromtimestamp(now, zone).replace(hour=0, minute=0, second=0, microsecond=0)
    cache = db.execute('SELECT data FROM settings WHERE id=9').fetchone()
    rows = json.loads(cache[0]).get('rows', []) if cache else []
    ips = [r[1] for r in rows if r[0] == key]
    if len(ips) != 1 or not ips[0]:
        return '实例缓存中无唯一公网 IP，请先核对同步状态。'
    ip = ips[0]
    nodes = db.execute("SELECT id FROM nodes WHERE ip=? AND phase!='retired'", (ip,)).fetchall()
    if len(nodes) != 1 or sum(r[1] == ip for r in rows) != 1:
        return '公网 IP 未唯一匹配节点和实例。'
    node = nodes[0][0]
    events = db.execute('SELECT stamp,old,new,verified FROM ip_changes WHERE instance=? OR node=?',
                        (key, node)).fetchall()
    daily = [r for r in events if r[0] >= today.timestamp()]
    reasons = []
    if len(daily) >= 2:
        reset = today + dt.timedelta(days=1)
        reasons.append(f'今日提交 {len(daily)}/2，已核实成功 {sum(bool(r[2]) for r in daily)} 次；'
                       f'失败也计入提交次数，北京时间 {reset:%Y-%m-%d %H:%M} 重置')
    until = max((r[0] + 1800 for r in events), default=0)
    if until > now:
        reasons.append(f'冷却至北京时间 {dt.datetime.fromtimestamp(until, zone):%Y-%m-%d %H:%M:%S}')
    if any(old == ip and (new or verified < 2) for _, old, new, verified in events):
        reasons.append('旧 IP 有已换出或核对未完成的记录')
    return f'#{node}：' + '；'.join(reasons) if reasons else '不在可操作名单，请检查同步、节点状态和到期时间。'


def candidate(page, key):
    if 'id="syncBusy"' in page:
        sys.exit('同步进行中，未提交。')
    matches = []
    for form in re.findall(r'<form\b[^>]*>(.*?)</form>', page, re.S):
        if 'name="action" value="change-ip"' not in form:
            continue
        fields = dict(re.findall(r'name="(instance|node|old)" value="([^"]+)"', form))
        if fields.get('instance') == key:
            matches.append(fields)
    if not matches:
        with sqlite3.connect('file:/var/lib/cdt-hub/pool.sqlite?mode=ro', uri=True) as db:
            sys.exit('未提交：' + limit_reason(db, key, time.time()))
    if len(matches) != 1:
        sys.exit('未提交：目标存在多个匹配。')
    row = matches[0]
    if not row.get('node', '').isdigit() or not ipaddress.IPv4Address(row.get('old', '')).is_global:
        sys.exit('节点或地址无效，未提交。')
    return row


def run(key):
    host = str(ipaddress.IPv4Address(json.loads((ROOT/'auth.json').read_text())['host'])) + ':8787'
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=str(ROOT/'cert.pem'))
    ctx.check_hostname = False  # Loopback only; pin the exact local certificate before sending credentials.
    pin = ssl.PEM_cert_to_DER_cert((ROOT/'cert.pem').read_text())
    headers = {'Host': host, 'Origin': 'https://' + host,
               'Content-Type': 'application/x-www-form-urlencoded'}

    def request(path, data=None):
        conn = http.client.HTTPSConnection('127.0.0.1', 8787, context=ctx, timeout=15)
        try:
            conn.connect()
            if conn.sock.getpeercert(binary_form=True) != pin:
                sys.exit('本机证书不匹配。')
            conn.request('GET' if data is None else 'POST', path,
                         None if data is None else urlencode(data), headers)
            res = conn.getresponse()
            body = res.read().decode('utf8', 'replace')
            if res.status != (200 if data is None else 303):
                if path == '/login' and res.status == 200:
                    sys.exit('管理员认证失败。')
                sys.exit(f'管理端 {path} HTTP {res.status}，未重试。')
            if path == '/login':
                sid = re.fullmatch(r'cdt=([\w-]+)', res.getheader('Set-Cookie', '').split(';')[0])
                if not sid:
                    sys.exit('未建立管理端会话。')
                headers['Cookie'] = sid[0]
            return body
        finally:
            conn.close()

    request('/login', dict(username='admin', password=getpass.getpass('CDT 管理员密码：')))
    page = request('/?view=reseller')
    token = re.search(r'name="csrf" value="([0-9a-f]{48})"', page)
    if not token:
        sys.exit('管理端会话校验失败。')
    csrf = token[1]
    try:
        row = candidate(page, key)
        print(f"{key} · #{row['node']} · 即将释放 {row['old']}，连接可能中断。")
        if input('确认无其他换址任务，输入 YES 执行一次：') != 'YES':
            sys.exit('已取消。')
        with sqlite3.connect('file:/var/lib/cdt-hub/pool.sqlite?mode=ro', uri=True) as db:
            last = db.execute('SELECT coalesce(max(rowid),0) FROM ip_changes').fetchone()[0]
            request('/reseller', dict(row, csrf=csrf, action='change-ip'))
            print('任务已提交，等待本次核对日志，不重试。', flush=True)
            deadline = time.monotonic() + 380
            while time.monotonic() < deadline:
                time.sleep(3)
                result = db.execute("""SELECT new,reason FROM ip_changes WHERE rowid>?
                    AND instance=? AND node=? AND old=? AND mode='手动' ORDER BY rowid LIMIT 1""",
                    (last, key, int(row['node']), row['old'])).fetchone()
                if result:
                    new, note = result
                    if not note or note.endswith('核对中'):
                        continue
                    print(f"换址核对 #{row['node']} · {note}")
                    if not new:
                        sys.exit('未确认新 IP，请勿重复提交。')
                    print('已核实新 IP：', new)
                    return
                page = request('/?view=reseller')
                if 'id="syncBusy"' not in page:
                    err = re.search(r'<p class="red">([^<]+)</p>', page)
                    sys.exit(html.unescape(err[1]) if err else '无本次换址记录，请核对同步状态。')
            sys.exit('等待超时，结果未知，不要重复提交。')
    finally:
        try:
            request('/logout', dict(csrf=csrf))
        except (OSError, http.client.HTTPException, SystemExit):
            print('未确认管理端会话已退出。', file=sys.stderr)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('instance')
    key = parser.parse_args().instance
    if not sys.stdin.isatty() or not re.fullmatch(r'i-[a-zA-Z0-9]{1,100}', key):
        parser.error('需要交互终端和一个完整实例 ID。')
    try:
        run(key)
    except (OSError, sqlite3.Error, http.client.HTTPException, ValueError, KeyboardInterrupt) as exc:
        sys.exit(f'{type(exc).__name__}，操作中断；如已提交请先核对记录，不要重试。')
