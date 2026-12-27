"""Reconstruct S5 distributions, policy decisions and training-only calibration."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import re
import statistics

from s1_evidence import EvidenceError
from s4_evidence import histogram, pattern_chunk, START, LENGTH, compute_checksum

HEADER=b'ARCEOS_S5_DATA_DISK_V1\n'
PRESSURE_TEST='sustained_pressure_reduces_without_accepting_one_spike'
CONTROL_TESTS=['rejects_invalid_configuration_and_keeps_all_windows_legal',
    'insufficient_samples_do_not_fake_latency_evidence',PRESSURE_TEST,
    'no_gain_probe_rolls_back_and_obeys_cooldown',
    'throughput_gain_is_kept_and_sparse_demand_releases_window',
    'latency_and_peer_limits_work_and_saturated_memory_blocks_growth']


class Policy:
    """Independent integer replay of the declared, allocation-free rule table."""
    def __init__(self,config):
        self.config=config;self.window=1;self.cooldown=0;self.healthy=0;self.bad=0
        self.sparse=0;self.retry=0;self.probe=None

    def reduce(self,reason):
        self.window=max(1,self.window//2);self.cooldown=2
        self.healthy=self.bad=self.sparse=0;self.probe=None
        return reason

    def observe(self,e):
        cfg=self.config;n=e['e2e']['count'];span=e['elapsed_ns'];used=e['dma_observed_max']
        if span<cfg['period_ns'] or used>32768:return 0
        if not e['backlog'] and e['e2e']['sum']*4<span:
            self.sparse=min(255,self.sparse+1)
            if self.sparse>=2 and self.window>1:return self.reduce(10)
        else:self.sparse=0
        if n<cfg['min_samples']:return 1
        saturated=used*10>=32768*9
        admission=e['admission_sum']//n;completion=e['completion_sum']//n
        reason=(7 if saturated and admission>completion//2 else
                8 if e['e2e']['p99']>cfg['latency_goal_ns'] else
                9 if e['peer_gap_ns']>cfg['peer_gap_goal_ns'] else None)
        if reason is not None:
            self.healthy=0;self.bad=min(255,self.bad+1)
            return self.reduce(reason) if self.bad>=2 and self.window>1 else reason
        self.bad=0
        if self.cooldown:
            self.cooldown-=1;return 2
        rate=n*1_000_000_000//span
        if self.probe:
            prior,base,left=self.probe;left-=1
            if left:self.probe=(prior,base,left);return 3
            self.probe=None
            if rate*1000<=base*(1000+cfg['minimum_gain_permille']):
                self.window=prior;self.cooldown=2;self.retry=4;self.healthy=0;return 6
            self.cooldown=2;self.healthy=0;return 5
        if self.retry:self.retry-=1;return 2
        if saturated:self.healthy=0;return 11
        if e['backlog'] and self.window<8:
            self.healthy=min(255,self.healthy+1)
            if self.healthy>=2:
                prior=self.window;self.window*=2;self.healthy=0;self.cooldown=2
                self.probe=(prior,rate,2);return 4
        else:self.healthy=0
        return 3


def records(text:str,prefix:str)->list[dict]:
    return [json.loads(line) for line in re.findall(r'^'+prefix+r' (\{[^\r\n]+\})\s*$',text,re.M)]


def validate_log(text:str,config:dict)->dict:
    if 'S5_FAIL' in text or re.search(r'(?i)\bpanic(?:ked)?\b',text) or len(re.findall(r'^S5_PASS\s*$',text,re.M))!=1:
        raise EvidenceError('S5 application did not finish exactly once')
    expected=dict(schema=1,**{k:config[k] for k in ('stage','repetition','seed','period_ns','min_samples',
        'latency_goal_ns','peer_gap_goal_ns','minimum_gain_permille','digest')},axtest=0)
    if records(text,'S5_CONFIG')!=[expected]:raise EvidenceError('S5 actual runtime configuration mismatch')
    actual_config=expected
    stage,rep=config['stage'],config['repetition']
    modes=[11] if stage==0 else [1,2,4,8] if stage==1 else [1,2,4,8,10,11]
    order=modes[rep%len(modes):]+modes[:rep%len(modes)]
    phases=records(text,'S5_PHASE');epochs=records(text,'S5_EPOCH');sequences=records(text,'S5_MODE')
    if [r['mode'] for r in sequences]!=order or len(phases)!=len(modes)*5:
        raise EvidenceError('S5 modes or phase matrix incomplete')
    phase_order=[1,2,3,4,0] if stage==2 else [0,1,3,2,4]
    all_keys={(r['mode'],r['position']) for r in phases}
    if len(all_keys)!=len(phases) or any((e['mode'],e['position']) not in all_keys for e in epochs):
        raise EvidenceError('duplicate or orphan S5 phase/epoch')
    for mode,sequence in zip(order,sequences):
        selected=[r for r in phases if r['mode']==mode]
        if [r['phase'] for r in selected]!=phase_order or [r['position'] for r in selected]!=list(range(5)):
            raise EvidenceError('S5 held-out workload order mismatch')
        if any(sequence.get(k)!=v for k,v in dict(stage=stage,repetition=rep,quota_end=0,trace_capacity=256).items()):
            raise EvidenceError('S5 sequence resources or identity mismatch')
        if not 0<sequence['dma_peak']<=32768 or sequence['work_ns']!=sum(r['wall_ns'] for r in selected):
            raise EvidenceError('S5 sequence work time or DMA accounting mismatch')
        if sequence['elapsed_ns']<sequence['work_ns'] or not 0<sequence['trace_reserved_bytes']<8*1048576:
            raise EvidenceError('S5 trace storage or elapsed duration invalid')
        policy=Policy(config);last_window=1 if mode==11 else 2 if mode==10 else mode
        for row in selected:
            phase=row['phase'];count=128 if phase==0 else 4096
            expected=dict(stage=stage,repetition=rep,requests=count,bytes=4096,device_reads=count,device_sectors=count*8,
                errors=0,failed=0,held_bytes=24576 if phase==3 else 0,quota_bytes_end=24576 if phase==3 else 0,
                quota_requests_end=6 if phase==3 else 0,quota_waiters_end=0,window_start=last_window,
                peer_target=count*16 if phase==2 else 0,peer_chunks=count*16 if phase==2 else 0)
            if any(row.get(k)!=v for k,v in expected.items()):raise EvidenceError('S5 unequal work or unretired resources')
            if not 0<row['io_finish_ns']<=row['wall_ns']:raise EvidenceError('invalid S5 completion times')
            for name in ('e2e','admission','completion'):
                derived=histogram(row[name],count)
                if any(row[name][f'p{p}']!=derived[f'p{p}_ns'] for p in (50,95,99)):
                    raise EvidenceError('S5 guest percentile mismatch')
                row[name+'_derived']=derived
            if row['e2e']['sum']!=row['admission']['sum']+row['completion']['sum']:
                raise EvidenceError('S5 latency decomposition mismatch')
            if phase==2:
                if row['peer_checksum']!=compute_checksum(count*16) or row['peer_max_gap_ns']<=0:
                    raise EvidenceError('S5 compute work/checksum differs')
            elif row['peer_checksum']!=0 or row['peer_max_gap_ns']!=0:
                raise EvidenceError('unexpected S5 compute work')
            interval=[e for e in epochs if e['mode']==mode and e['position']==row['position']]
            if len(interval)!=row['epochs'] or (mode<10 and (interval or row['monitor_ns'])):
                raise EvidenceError('S5 monitor-off path did extra observation work')
            if mode>=10:
                if not interval or row['monitor_ns']<=0:raise EvidenceError('monitoring did not execute')
                bins={};total=0;maximum=0;last_end=0;admission=completion=0
                for index,e in enumerate(interval):
                    if any(e.get(k)!=v for k,v in dict(stage=stage,repetition=rep,phase=phase,epoch=index,before=last_window).items()):
                        raise EvidenceError('S5 epoch identity or window continuity differs')
                    if e['elapsed_ns']!=e['end_ns']-last_end or e['elapsed_ns']<=0 or e['end_ns']>row['wall_ns']:
                        raise EvidenceError('S5 epoch clock discontinuity')
                    last_end=e['end_ns'];derived=histogram(e['e2e'],e['e2e']['count'])
                    if e['e2e']['p99']!=derived['p99_ns']:raise EvidenceError('S5 interval P99 differs from bins')
                    if e['e2e']['sum']!=e['admission_sum']+e['completion_sum']:
                        raise EvidenceError('S5 interval times do not add up')
                    if not 0<=e['dma_observed_max']<=32768 or e['after'] not in (1,2,4,8):
                        raise EvidenceError('S5 resource or legal-window limit exceeded')
                    if mode==11:
                        reason=policy.observe(e)
                        if (e['after'],e['reason'])!=(policy.window,reason):raise EvidenceError('S5 control decision does not follow frozen rules')
                    elif (e['before'],e['after'],e['reason'],e['policy_ns'])!=(2,2,254,0):
                        raise EvidenceError('monitor-only mode changed the window')
                    last_window=e['after'];total+=e['e2e']['sum'];maximum=max(maximum,e['e2e']['max'])
                    admission+=e['admission_sum'];completion+=e['completion_sum']
                    for i,n in e['e2e']['bins']:bins[i]=bins.get(i,0)+n
                if sorted(bins.items())!=[tuple(v) for v in row['e2e']['bins']] or total!=row['e2e']['sum'] or maximum!=row['e2e']['max']:
                    raise EvidenceError('S5 time-series bins do not reconstruct whole-phase observations')
                if admission!=row['admission']['sum'] or completion!=row['completion']['sum']:
                    raise EvidenceError('S5 interval stages do not reconstruct the phase')
            if row['window_end']!=last_window:raise EvidenceError('S5 end window mismatch')
            row['iops']=count*1e9/row['wall_ns'];row['mib_s']=row['iops']/256
        if sequence['final_window']!=last_window:raise EvidenceError('S5 final controller state mismatch')
    if stage==0:
        probe=r'^S5_SHRINK held_before=16384 held_after=16384 batches_before=4 batches_after=4 pending=1 final_bytes=0 final_requests=0\s*$'
        if len(re.findall(probe,text,re.M))!=1:raise EvidenceError('native in-flight shrink proof missing')
        if not any(e['after']>e['before'] for e in epochs) or not any(e['after']<e['before'] for e in epochs):
            raise EvidenceError('native controlled load did not demonstrate both directions')
    return dict(config=actual_config,phases=phases,epochs=epochs,sequences=sequences)


def calibrate(training:list[dict],protocol:dict)->dict:
    rows=[p for r in training for p in r['phases']]
    if len(training)!=3 or any(r['config']['stage']!=1 for r in training):raise EvidenceError('training set incomplete')
    burst=[r for r in rows if r['mode']==2 and r['phase']==1]
    compute=[r for r in rows if r['mode']==2 and r['phase']==2]
    rates=[r['iops'] for r in burst];center=statistics.median(rates)
    mad=statistics.median(abs(v-center) for v in rates)
    goal=lambda values:max(1_000_000,int(statistics.median(values)*2))
    fixed={mode:statistics.median(s['work_ns'] for r in training for s in r['sequences'] if s['mode']==mode) for mode in (1,2,4,8)}
    return dict(schema=1,period_ns=protocol['period_ns'],
        min_samples=max(32,min(128,int(center*protocol['period_ns']/1e9/4))),
        latency_goal_ns=goal([r['e2e_derived']['p99_ns'] for r in burst]),
        peer_gap_goal_ns=goal([r['peer_max_gap_ns'] for r in compute]),
        minimum_gain_permille=max(100,min(500,int(2000*mad/center))),
        selected_fixed_window=min(fixed,key=fixed.get),training_seed=protocol['training_seed'],evaluation_seed=protocol['evaluation_seed'],
        formula='W2 burst: target=2*median(P99); peer=2*median(max gap); samples=clamp(rate*period/4,32,128); gain=clamp(2*MAD/rate,0.10,0.50)',
        training_fixed_work_ns={str(k):v for k,v in fixed.items()})


def configuration(stage:int,rep:int,protocol:dict,frozen:dict|None=None)->dict:
    cfg=dict(period_ns=protocol['period_ns'],min_samples=32,latency_goal_ns=200_000_000,
             peer_gap_goal_ns=200_000_000,minimum_gain_permille=100)
    identity=frozen if frozen is not None else dict(schema=1,role='diagnostic_or_training_defaults',**cfg)
    if frozen is not None:cfg={k:frozen[k] for k in cfg}
    digest=hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return dict(stage=stage,repetition=rep,seed=protocol['evaluation_seed'] if stage==2 else protocol['training_seed'],**cfg,digest=digest)


def header(config:dict)->bytes:
    fields=[config[k] for k in ('stage','repetition','seed','period_ns','min_samples','latency_goal_ns','peer_gap_goal_ns','minimum_gain_permille','digest')]
    return HEADER+(' '.join(map(str,fields))+'\n').encode()


def verify_image(path:Path,config:dict)->dict:
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        expected=header(config)
        if stream.read(len(expected))!=expected:raise EvidenceError('S5 disk identity/configuration mismatch')
        stream.seek(START)
        for offset in range(START,START+LENGTH,1048576):
            actual=stream.read(1048576)
            if actual!=pattern_chunk(offset):raise EvidenceError('S5 host data readback differs')
            digest.update(actual)
    return dict(verified_bytes=LENGTH,sha256=digest.hexdigest(),errors=0)
