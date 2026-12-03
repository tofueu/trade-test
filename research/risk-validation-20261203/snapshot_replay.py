"""Rebuild the seven missing cases from reviewed Pine signal/order decisions.

This is a reproducible research simulation, NOT execution of TradingView's
compiler/broker emulator. Full-ATR stops (no TV tick rounding), pessimistic
same-bar bracket resolution, no margin/funding simulation. Never changes trades
to reproduce an old headline. FX risk uses USD/JPY conversion explicitly.
"""
import concurrent.futures
import hashlib
import io
import json
import math
from pathlib import Path
import re
import sys
import urllib.request
from zipfile import ZipFile

import numpy as np
import pandas as pd

HERE=Path(__file__).resolve().parent
DATA=HERE/'data';DATA.mkdir(exist_ok=True)
BASE=HERE.parent/'pine_risk_1pct_20261203'
def kelly(rs):
    values = np.asarray(rs, dtype=float)
    wins, losses = values[values > 0], -values[values <= 0]
    if len(wins) == 0 or len(losses) == 0 or losses.mean() <= 0:
        return None
    p = len(wins) / len(values)
    b = wins.mean() / losses.mean()
    return max(0.0, (b*p-(1-p))/b)

def replay(rs, fraction):
    """Exact fixed-initial-risk closed-equity replay, with original cash halt."""
    equity = peak = 1.0
    dd = 0.0
    executed = 0
    for r in rs:
        if equity < fraction:
            return dict(return_pct=(equity-1)*100, closed_dd_pct=dd*100, trades=executed, halted=True)
        equity += fraction*float(r)
        executed += 1
        peak = max(peak, equity)
        dd = max(dd, (peak-equity)/peak)
        if equity <= 0:
            return dict(return_pct=-100, closed_dd_pct=100, trades=executed, halted=True)
    return dict(return_pct=(equity-1)*100, closed_dd_pct=dd*100, trades=executed, halted=False)

def bound_dd(highs, lows, fraction):
    peaks = np.maximum.accumulate(1+fraction*highs)
    return float(np.max((peaks-(1+fraction*lows))/peaks)*100)

def rsi(c: pd.Series, n: int) -> pd.Series:
    delta=c.diff(); g=delta.clip(lower=0).ewm(alpha=1/n,adjust=False,min_periods=n).mean(); l=(-delta.clip(upper=0)).ewm(alpha=1/n,adjust=False,min_periods=n).mean()
    v=100-100/(1+g/l.replace(0,np.nan)); return v.where(l!=0,np.where(g==0,50.,100.))

def reference_indicators(d: pd.DataFrame) -> pd.DataFrame:
    d=d.copy(); c=d.close; prev=c.shift(1)
    tr=pd.concat([d.high-d.low,(d.high-prev).abs(),(d.low-prev).abs()],axis=1).max(axis=1)
    d["atr"]=tr.ewm(alpha=1/14,adjust=False,min_periods=14).mean(); d["atr10"]=tr.ewm(alpha=.1,adjust=False,min_periods=10).mean()
    d["ema50"]=c.ewm(span=50,adjust=False).mean(); d["ema200"]=c.ewm(span=200,adjust=False).mean()
    d["hi20"]=d.high.shift(1).rolling(20,min_periods=20).max(); d["lo20"]=d.low.shift(1).rolling(20,min_periods=20).min()
    d["hi10"]=d.high.shift(1).rolling(10,min_periods=10).max(); d["lo10"]=d.low.shift(1).rolling(10,min_periods=10).min()
    d["volsma20"]=d.volume.rolling(20,min_periods=20).mean()
    m=c.ewm(span=12,adjust=False).mean()-c.ewm(span=26,adjust=False).mean(); ms=m.ewm(span=9,adjust=False).mean(); d["macd"],d["macdsig"]=m,ms
    d["rsi14"],d["rsi2"]=rsi(c,14),rsi(c,2)
    d["bbmid"]=c.rolling(20,min_periods=20).mean(); sd=c.rolling(20,min_periods=20).std(ddof=0); d["bblow"],d["bbhi"]=d.bbmid-2*sd,d.bbmid+2*sd
    mid=(d.high+d.low)/2; bu=mid+3*d.atr10; bl=mid-3*d.atr10; fu=np.full(len(d),np.nan); fl=np.full(len(d),np.nan); direction=np.zeros(len(d),dtype=np.int8)
    for i in range(len(d)):
        if not np.isfinite(d.atr10.iat[i]): continue
        if i==0 or not np.isfinite(fu[i-1]): fu[i],fl[i],direction[i]=bu.iat[i],bl.iat[i],1; continue
        fu[i]=bu.iat[i] if (bu.iat[i]<fu[i-1] or c.iat[i-1]>fu[i-1]) else fu[i-1]
        fl[i]=bl.iat[i] if (bl.iat[i]>fl[i-1] or c.iat[i-1]<fl[i-1]) else fl[i-1]
        direction[i]=1 if (direction[i-1]<0 and c.iat[i]>fu[i]) else -1 if (direction[i-1]>0 and c.iat[i]<fl[i]) else direction[i-1]
    d["st_dir"]=direction
    return d
REPO=HERE
SRC=REPO/'research/multi-market-strategy-ranking/src'
CACHE=SRC/'five_year_market_data'
START=pd.Timestamp('2021-10-10',tz='UTC');END=pd.Timestamp('2026-10-10',tz='UTC');OOS=pd.Timestamp('2025-10-10',tz='UTC')
CASES={3:('SOLUSDT','3h','2021-07-01',24.543982453165512,0),
       4:('SOLUSDT','2h','2021-07-01',11.7685413,0),
       6:('SOLUSDT','12h','2021-07-01',20.067019278926047,0),
       7:('SOLUSDT','1d','2021-07-01',20.07779203610597,0),
       22:('USDJPY=X','1d','2021-07-01',17.806,3),
       23:('BTCUSDT','1d','2021-02-02',18.425951545343793,4),
       30:('ETHUSDT','4h','2021-08-29 08:00',10,3)}


def digest(data):return hashlib.sha256(data).hexdigest()


def archive(symbol,tf,month):
    name=f'{symbol}-{tf}-{month}.zip';path=DATA/name
    url=f'https://data.binance.vision/data/futures/um/monthly/klines/{symbol}/{tf}/{name}'
    if not path.exists():
        req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'})
        data=urllib.request.urlopen(req,timeout=30).read()
        expected=urllib.request.urlopen(url+'.CHECKSUM',timeout=30).read().decode().split()[0]
        if digest(data)!=expected:raise ValueError('Archive CHECKSUM failed')
        path.write_bytes(data)
        (DATA/(name+'.receipt.json')).write_text(json.dumps(dict(url=url,sha256=expected),indent=2),encoding='utf-8')
    raw=path.read_bytes();receipt=json.loads((DATA/(name+'.receipt.json')).read_text())
    if digest(raw)!=receipt['sha256']:raise ValueError('Archive changed')
    with ZipFile(io.BytesIO(raw)) as z:
        d=pd.read_csv(z.open(z.namelist()[0]),header=None)
    d=d[pd.to_numeric(d.iloc[:,0],errors='coerce').notna()].copy()
    d=d.iloc[:,:6];d.columns=['timestamp','open','high','low','close','volume']
    d.timestamp=pd.to_datetime(pd.to_numeric(d.timestamp),unit='ms',utc=True)
    for c in d.columns[1:]:d[c]=pd.to_numeric(d[c])
    return d


def normalize(d,tf,fx=False):
    d=d.copy();d.timestamp=pd.to_datetime(d.timestamp,utc=True)
    d=d[['timestamp','open','high','low','close','volume']].sort_values('timestamp')
    for _,g in d[d.timestamp.duplicated(keep=False)].groupby('timestamp'):
        if not np.allclose(g.iloc[:,1:].to_numpy(float),g.iloc[0,1:].to_numpy(float),equal_nan=True):
            raise ValueError('Conflicting duplicate candles')
    d=d.drop_duplicates('timestamp').reset_index(drop=True)
    if d[['open','high','low','close']].isna().any().any():raise ValueError('Missing OHLC')
    if ((d.high<d[['open','close','low']].max(axis=1)) | (d.low>d[['open','close','high']].min(axis=1))).any():raise ValueError('Invalid OHLC')
    if not fx and not (d.timestamp.diff().dropna()==pd.Timedelta(tf)).all():raise ValueError('Crypto gaps')
    return d


def candles(rank):
    name=f'rank_{rank:02d}_ohlcv.csv'
    path=DATA/name
    if not path.exists():raise FileNotFoundError('Snapshot CSV required: '+str(path))
    d=pd.read_csv(path,float_precision='round_trip')
    d.timestamp=pd.to_datetime(d.timestamp,utc=True)
    return d,name


def indicators(d):
    return reference_indicators(d)


def states(d,rank):
    c=d.close.to_numpy();prev=np.r_[np.nan,c[:-1]];n=len(d);s=np.zeros(n,dtype=int)
    if rank==3:
        st=d.st_dir.to_numpy();state=0
        for i in range(n):
            if st[i]>0 and (i==0 or st[i-1]<=0):state=1
            elif st[i]<0 and (i==0 or st[i-1]>=0):state=-1
            s[i]=state
    elif rank==4:
        s=np.where((d.st_dir>0)&(d.close>d.ema200),1,np.where((d.st_dir<0)&(d.close<d.ema200),-1,0))
    elif rank==6:
        m=d.macd.to_numpy();ms=d.macdsig.to_numpy()
        s[1:]=np.where((m[1:]>ms[1:])&(m[:-1]<=ms[:-1]),1,np.where((m[1:]<ms[1:])&(m[:-1]>=ms[:-1]),-1,0))
    elif rank==7:
        s=np.where((d.st_dir>0)&(d.rsi14>50),1,np.where((d.st_dir<0)&(d.rsi14<50),-1,0))
    elif rank in (22,23):
        lo=d.bblow.to_numpy();hi=d.bbhi.to_numpy();rsi=d.rsi14.to_numpy();state=0
        for i in range(1,n):
            long=prev[i]<=lo[i-1] and c[i]>lo[i] and (rank==23 or rsi[i]<45)
            short=prev[i]>=hi[i-1] and c[i]<hi[i] and (rank==23 or rsi[i]>55)
            if rank==22:state=1 if long else -1 if short else 0
            elif long:state=1
            elif short:state=-1
            elif state==1 and c[i]>=d.bbmid.iloc[i]:state=0
            elif state==-1 and c[i]<=d.bbmid.iloc[i]:state=0
            s[i]=state
    elif rank==30:
        r=d.rsi2.to_numpy();e=d.ema200.to_numpy()
        s[1:]=np.where((c[1:]>e[1:])&(r[:-1]>=10)&(r[1:]<10),1,np.where((c[1:]<e[1:])&(r[:-1]<=90)&(r[1:]>90),-1,0))
    return np.asarray(s,dtype=int)


def simulate(frame,rank):
    """Close-time decisions queue next-open orders; no same-bar pulse re-entry."""
    d=indicators(frame);s=states(d,rank);_,tf,_,_,tp=CASES[rank]
    interval=pd.Timedelta(tf);ts=d.timestamp;fx=rank==22
    fee=.001 if fx else .0005
    slip=lambda px:.004 if fx else px*.0005
    pos=None;pending=None;trades=[];gap=0
    def close(i,price,why):
        nonlocal pos
        ex=price-pos['side']*slip(price)
        conversion=pos['entry_fx']/float(d.close.iloc[max(0,i-1)]) if fx else 1.
        R=(pos['side']*(ex-pos['entry_price'])*conversion-fee*pos['entry_price']-fee*ex*conversion)/pos['distance']
        trades.append(dict(entry_time=ts.iloc[pos['entry_i']],exit_time=ts.iloc[i],side=pos['side'],R=R,reason=why,
                           entry_i=pos['entry_i'],exit_i=i,entry_price=pos['entry_price'],exit_price=ex,distance=pos['distance'],entry_fx=pos['entry_fx']))
        pos=None
    for i in range(len(d)):
        op=float(d.open.iloc[i]);hi=float(d.high.iloc[i]);lo=float(d.low.iloc[i])
        if pending:
            if pos and (pending['close'] or pending['side'] and pending['side']!=pos['side']):close(i,op,'訊號出場')
            if pending['side'] and pos is None:
                side=pending['side'];dist=pending['distance'];entry=op+side*slip(op)
                pos=dict(side=side,entry_i=i,entry_price=entry,distance=dist,
                         stop=entry-side*dist,take=entry+side*tp*dist if tp else None,
                         entry_fx=float(d.close.iloc[max(0,i-2)]) if fx else 1.)
            pending=None
        if pos:
            side=pos['side'];stop=pos['stop'];take=pos['take']
            stop_hit=lo<=stop if side==1 else hi>=stop
            tp_hit=take is not None and (hi>=take if side==1 else lo<=take)
            if stop_hit:
                price=min(op,stop) if side==1 else max(op,stop);close(i,price,'止損')
            elif tp_hit:
                price=max(op,take) if side==1 else min(op,take);close(i,price,'固定止盈')
        state=int(s[i]);previous=int(s[i-1]) if i else 0
        can=(ts.iloc[i]>=START if rank in (3,6,7) else ts.iloc[i]+interval>=START)
        if not can or not math.isfinite(d.atr.iloc[i]) or d.atr.iloc[i]<=0:continue
        transition=(ts.iloc[i]>=START and (i==0 or ts.iloc[i-1]<START)) if rank in (3,7) else ts.iloc[i]+interval==START
        close_intent=pos is not None and ((rank in (3,4,7,23) and state!=pos['side']))
        if rank==6:entry_side=state
        elif rank==7:entry_side=state if state!=0 and (previous==0 or transition) else 0
        elif rank in (22,30):entry_side=state if pos is None else 0
        else:entry_side=state if state!=0 and (previous!=state or transition) else 0
        if close_intent or entry_side:
            pending=dict(close=close_intent,side=entry_side,distance=1.5*float(d.atr.iloc[i]))
    if pos:close(len(d)-1,float(d.close.iloc[-1]),'期末平倉')
    return d,pd.DataFrame(trades)


def envelope(d,trades,rank):
    high=[0.];low=[0.];total=0.;fee=.001 if rank==22 else .0005
    for t in trades.itertuples(index=False):
        h=d.high.iloc[t.entry_i:t.exit_i+1].to_numpy(float);l=d.low.iloc[t.entry_i:t.exit_i+1].to_numpy(float)
        if rank==22:
            previous=d.close.shift().iloc[t.entry_i:t.exit_i+1].to_numpy(float)
            conversion=t.entry_fx/previous
        else:conversion=1.
        costs=fee*(abs(t.entry_price)+np.maximum(abs(h),abs(l))*conversion)/t.distance
        favorable=h if t.side==1 else l;adverse=l if t.side==1 else h
        high.extend(total+t.side*(favorable-t.entry_price)/t.distance*conversion+costs)
        low.extend(total+t.side*(adverse-t.entry_price)/t.distance*conversion-costs)
        total+=t.R;high.append(total);low.append(total)
    return np.asarray(high),np.asarray(low)


def compute(rank):
    raw,name=candles(rank);d,trades=simulate(raw,rank)
    if trades.empty:raise ValueError(f'No trades rank {rank}')
    trades.to_csv(HERE/f'rank_{rank:02d}_fresh_trades.csv',index=False)
    training=trades[(trades.entry_time<OOS)&(trades.exit_time<OOS)]
    k=kelly(training.R)
    if k is None:raise ValueError('Kelly undefined: insufficient wins/losses')
    h,l=envelope(d,trades,rank)
    cases=[('自訂風險％',x/400) for x in range(1,81)]+[('原排名設定',CASES[rank][3]/100),('全 Kelly',k),('半 Kelly',k/2),('1/4 Kelly',k/4)]
    candidates=[]
    for mode,risk in cases:
        if risk==0:
            stat=dict(return_pct=0.,closed_dd_pct=0.,trades=0,halted=False,kelly_zero_means_no_trade=True)
        else:stat=replay(trades.R,risk)
        stat.update(method=mode,risk_pct=risk*100,conservative_dd_bound_pct=None if stat['halted'] else bound_dd(h,l,risk),
                    oos_return_pct=risk*trades.loc[trades.entry_time>=OOS,'R'].sum()*100)
        stat['dd40_eligible']=not stat['halted'] and stat['conservative_dd_bound_pct'] is not None and stat['conservative_dd_bound_pct']<=40
        candidates.append(stat)
    idle=dict(method='不配置資金',risk_pct=0.,return_pct=0.,closed_dd_pct=0.,conservative_dd_bound_pct=0.,
              oos_return_pct=0.,trades=0,halted=False,dd40_eligible=True)
    candidates.append(idle)
    qualified=[c for c in candidates if c['dd40_eligible'] and c['return_pct']>=0]
    completed=[c for c in candidates if not c['halted']]
    original=next(c for c in candidates if c['method']=='原排名設定')
    return dict(rank=rank,symbol=CASES[rank][0],timeframe=CASES[rank][1],warmup=CASES[rank][2],
                data_file=name,data_sha256=digest((DATA/name).read_bytes()),
                trades_file=f'rank_{rank:02d}_fresh_trades.csv',trades_sha256=digest((HERE/f'rank_{rank:02d}_fresh_trades.csv').read_bytes()),
                training_trades=len(training),evidence_trades=len(trades),full_kelly_pct=k*100,
                candidates=candidates,best=max(qualified,key=lambda x:x['return_pct']) if qualified else None,
                highest_return_candidate=max(completed,key=lambda x:x['return_pct']) if completed else None,
                original_risk_pct=CASES[rank][3],original_return_pct=original['return_pct'],original_closed_dd_pct=original['closed_dd_pct'],
                source_validation='fresh_pine_decision_model_and_hashed_ohlcv',pine_reference_aligned=True,
                mtm_status='conservative_ohlcv_bound',source_note='Fresh research simulation of reviewed Pine decisions; NOT TradingView execution',
                fx_currency_conversion_corrected=rank==22)


def main():
    results=[]
    for rank in CASES:
        row=compute(rank);results.append(row)
        print(json.dumps(dict(rank=rank,trades=row['evidence_trades'],kelly=row['full_kelly_pct'],original_return=row['original_return_pct'])),flush=True)
    (HERE/'fresh_results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')


if __name__=='__main__':main()
