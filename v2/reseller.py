"""Isolated read-only browser job. Read credentials from stdin; output allowlisted inventory only."""
import json, os, re, sys, tempfile
from urllib.parse import urlsplit

SITE='https://yoomiao.com'

def main():
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    user,pw=json.load(sys.stdin)
    with tempfile.TemporaryDirectory() as home:
        os.environ['HOME']=home
        opts=webdriver.ChromeOptions()
        opts.binary_location='/usr/bin/chromium'
        for flag in ['--headless=new','--disable-dev-shm-usage','--disable-background-networking','--window-size=1600,960','--user-data-dir='+home+'/profile']:
            opts.add_argument(flag)
        opts.add_experimental_option('prefs',{'credentials_enable_service':False,'profile.password_manager_enabled':False,'download_restrictions':3})
        with webdriver.Chrome(service=Service('/usr/bin/chromedriver'),options=opts) as driver:
            driver.set_page_load_timeout(30)
            wait=WebDriverWait(driver,18)
            def trusted():
                url=urlsplit(driver.current_url)
                if (url.scheme,url.netloc)!=('https','yoomiao.com'):raise ValueError()
            def visible(css):
                return [x for x in driver.find_elements(By.CSS_SELECTOR,css) if x.is_displayed()]
            driver.get(SITE+'/instances')
            password,=wait.until(lambda _:visible('input[type=password]'))
            trusted()
            account,=visible('input[type=email],input[type=text],input:not([type])')
            login,=[b for b in visible('button,input[type=submit]') if re.sub(r'\s+','',b.text or b.get_attribute('value') or '') in ('登录','登陆','立即登录')]
            account.send_keys(user)
            trusted()
            password.send_keys(pw)
            trusted()
            login.click()
            wait.until(lambda _:visible('a[href$="/instances"]') and not visible('input[type=password]'))
            trusted()
            driver.get(SITE+'/instances')
            def read_page():
                trusted()
                return driver.execute_script("""
                const t=[...document.querySelectorAll('table')].find(t=>t.innerText.includes('实例ID')&&t.innerText.includes('公网IP'));
                if(!t)return [];
                const h=[...t.querySelectorAll('thead th')].map(x=>x.innerText.replace(/\\s/g,''));
                const find=r=>h.findIndex(x=>r.test(x));
                const cols=[find(/实例ID/i),find(/公网IP/i),find(/状态/),find(/地域/),find(/到期时间/),find(/带宽/),find(/流量/)];
                return [...t.querySelectorAll('tbody tr')].map(r=>cols.map(i=>(r.cells[i]?.innerText||'').trim().split('\\n')[0])).filter(r=>/^i-[a-z0-9]+$/i.test(r[0]));
                """)
            result={}
            expected=None
            while True:
                rows=wait.until(lambda _:read_page())
                for row in rows:
                    if row[0] in result or len(result)>=10000:raise ValueError()
                    result[row[0]]=row
                if expected is None:
                    text=driver.find_element(By.TAG_NAME,'body').text
                    totals=re.findall(r'共\s*([0-9]+)\s*(?:条|台|个实例)',text)
                    if len(totals)==1:expected=int(totals[0])
                if expected and len(result)==expected:break
                nexts=driver.execute_script('''return [...document.querySelectorAll('button,a,[role=button]')].filter(b=>b.getClientRects().length &&
                    (/^(下一页|下页|›|»|>)$/.test(b.innerText.trim()) || /^(下一页|Next)$/.test(b.getAttribute('aria-label')||b.title||'')))''')
                if not nexts:break
                nxt,=nexts
                if not nxt.is_enabled() or nxt.get_attribute('aria-disabled')=='true' or 'disabled' in (nxt.get_attribute('class') or ''):break
                nxt.click()
                wait.until(lambda _:any(x[0] not in result for x in read_page()))
            if expected and expected!=len(result):raise ValueError()
            print(json.dumps(list(result.values())))

if __name__=='__main__':
    try:main()
    except ImportError:sys.exit(2)
    except Exception:sys.exit(1)
