"""Read-only inventory. Every manual sync uses a new, short-lived session."""
import ipaddress
import re
import aiohttp

SITE='https://yoomiao.com'
STATES={'running':'运行中','stopped':'已停止','starting':'启动中','stopping':'停止中'}

class SyncError(Exception):
    pass

async def request(session,method,path,**kwargs):
    async with session.request(method,SITE+path,allow_redirects=False,**kwargs) as response:
        if response.status!=200:
            raise SyncError(('登录' if method=='POST' else '读取实例')+'失败：HTTP '+str(response.status))
        result=await response.json()
        if result.get('code')!=200:
            raise SyncError('登录未通过，请核对账号密码或验证要求。' if method=='POST' else '实例列表请求未通过，请检查会话与读取权限。')
        return result['data']

async def inventory(account,password):
    timeout=aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout,trust_env=False) as session:
        user=await request(session,'POST','/api/login',json={'username':account,'password':password})
        if not isinstance(user,dict) or 'user_id' not in user:
            raise SyncError('无法确认登录成功。')
        rows={}
        page=1
        while True:
            data=await request(session,'GET','/api/instances',params={
                'page':page,'sort_column':'created_at','sort_order':'desc'})
            if page==1:
                total,pages=data['total'],data['pages']
                if not (type(total) is int and type(pages) is int and 0<=total<=10000 and
                        (1<=pages<=total if total else pages in (0,1))):
                    raise SyncError('实例总数或分页信息不符合预期。')
            if (data['page']!=page or data['total']!=total or data['pages']!=pages or
                    not isinstance(data['items'],list) or (total and not data['items'])):
                raise SyncError('同步期间分页发生变化，请重新同步。')
            for item in data['items']:
                key=item['instance_id']
                if not re.fullmatch('i-[a-zA-Z0-9]{1,100}',key) or key in rows:
                    raise SyncError('实例 ID 无效或重复，请重新同步。')
                ip=item['public_ip']
                ip=str(ipaddress.ip_address(ip)) if ip and ip not in ('-','—') else ''
                state=item['status']
                if not isinstance(state,str) or len(state)>40:raise SyncError('实例状态格式异常。')
                rows[key]=[key,ip,STATES.get(state.lower(),state)]
            if page>=pages:break
            page+=1
        if len(rows)!=total:raise SyncError('已读取数量与平台总数不符。')
        return list(rows.values())
