import hashlib, hmac, json, time, urllib.request as http

def api(c,action,**args):
    host='dnspod.tencentcloudapi.com'
    stamp=str(int(time.time()))
    day=time.strftime('%Y-%m-%d',time.gmtime(int(stamp)))
    scope=day+'/dnspod/tc3_request'
    body=json.dumps(dict(Domain=c['zone'],**args)).encode()
    sha=lambda b: hashlib.sha256(b).hexdigest()
    ct='application/json; charset=utf-8'
    signed='content-type;host'
    canonical=f'POST\n/\n\ncontent-type:{ct}\nhost:{host}\n\n{signed}\n{sha(body)}'
    alg='TC3-HMAC-SHA256'
    msg=f'{alg}\n{stamp}\n{scope}\n{sha(canonical.encode())}'
    key=('TC3'+c['key']).encode()
    for part in (day,'dnspod','tc3_request',msg):
        key=hmac.digest(key,part.encode(),'sha256')
    auth=f"{alg} Credential={c['id']}/{scope}, SignedHeaders={signed}, Signature={key.hex()}"
    req=http.Request('https://'+host+'/',body,{'Content-Type':ct,'Authorization':auth,
        'X-TC-Timestamp':stamp,'X-TC-Action':action,'X-TC-Version':'2021-03-23'})
    with http.urlopen(req,timeout=5) as res:
        out=json.load(res)['Response']
    if 'Error' in out:
        code=out['Error']['Code']
        if action=='DescribeRecordList' and code=='ResourceNotFound.NoDataOfRecord':
            return {'RecordList':[]}
        raise RuntimeError(action+' '+code+' '+out.get('RequestId',''))
    return out

def records(c):
    result=api(c,'DescribeRecordList',SubDomain=c['sub'],RecordType='A',RecordLineId='0',Limit=3000)
    rows=result['RecordList']
    if len(rows)>=3000:
        raise RuntimeError('记录过多，暂停同步')
    return {int(r['RecordId']):r for r in rows if r['Name'].lower()==c['sub']
            and r['Type']=='A' and str(r['LineId'])=='0'}
