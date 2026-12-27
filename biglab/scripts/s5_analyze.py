"""Export S5 held-out policy comparisons and measured-time feedback traces."""
from __future__ import annotations
import argparse
import csv
import hashlib
import json
from pathlib import Path
import statistics

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from s4_evidence import histogram

MODES=[1,2,4,8,10,11]
LABELS={1:'Fixed W1',2:'Fixed W2',4:'Fixed W4',8:'Fixed W8',10:'Monitor W2',11:'Adaptive'}
PHASES={0:'Sparse',1:'Burst',2:'Compute',3:'DMA pressure',4:'Recovery'}
REASONS=['period','insufficient','cooldown','healthy','probe_up','gain','no_gain','quota','latency','peer','sparse','saturated']


def distribution(values):
    values=sorted(values);center=statistics.median(values)
    q1,_,q3=statistics.quantiles(values,n=4,method='inclusive')
    return dict(median=center,q1=q1,q3=q3,min=min(values),max=max(values),mad=statistics.median(abs(v-center) for v in values))


def write_csv(path,rows):
    with path.open('w',encoding='utf-8',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=sorted({k for r in rows for k in r}));writer.writeheader();writer.writerows(rows)


def merged(rows):
    bins={}
    for r in rows:
        for i,n in r['e2e']['bins']:bins[i]=bins.get(i,0)+n
    value=dict(count=sum(r['e2e']['count'] for r in rows),sum=sum(r['e2e']['sum'] for r in rows),
        max=max(r['e2e']['max'] for r in rows),bins=sorted(bins.items()))
    return histogram(value,value['count'])


def analyze(evidence,output):
    review=json.loads((evidence/'review.json').read_text(encoding='utf-8'))
    if review['status']!='passed':raise ValueError('S5 independent review must pass first')
    output.mkdir(parents=True,exist_ok=True)
    (output/'raw-runs.json').write_text(json.dumps(review['runs'],indent=2)+'\n',encoding='utf-8')
    phase_rows,epoch_rows,sequence_rows=[],[],[]
    for run in review['runs']:
        source=run['source_log']
        for p in run['phases']:
            row={k:v for k,v in p.items() if not isinstance(v,(dict,list))}
            row.update(source_log=source,e2e_p99_ms=p['e2e_derived']['p99_ns']/1e6,
                admission_mean_ms=p['admission_derived']['mean_ns']/1e6,
                completion_mean_ms=p['completion_derived']['mean_ns']/1e6,wall_s=p['wall_ns']/1e9,
                peer_max_gap_ms=p['peer_max_gap_ns']/1e6)
            phase_rows.append(row)
        for e in run['epochs']:
            n=e['e2e']['count']
            row={k:v for k,v in e.items() if not isinstance(v,(dict,list))}
            row.update(source_log=source,samples=n,logical_ns=e['e2e']['sum'],
                iops=n*1e9/e['elapsed_ns'],p99_ms=e['e2e']['p99']/1e6 if n else None,
                dma_kib=e['dma_observed_max']/1024,
                valid_samples=n>=run['config']['min_samples'] and e['elapsed_ns']>=run['config']['period_ns'],
                min_samples=run['config']['min_samples'],latency_goal_ns=run['config']['latency_goal_ns'],
                reason_name=REASONS[e['reason']] if e['reason']<len(REASONS) else 'monitor_only')
            epoch_rows.append(row)
        for s in run['sequences']:
            mode=s['mode'];phases=[p for p in run['phases'] if p['mode']==mode]
            epochs=[e for e in run['epochs'] if e['mode']==mode]
            combined=merged(phases);requests=sum(p['requests'] for p in phases)
            pressure=next(p for p in phases if p['phase']==3)
            pressure_epochs=[e for e in epochs if e['phase']==3]
            burst=next(p for p in phases if p['phase']==1)
            growth=[e['end_ns']/1e6 for e in epochs if e['phase']==1 and e['after']>e['before']]
            settled=[e['end_ns']/1e6 for e in pressure_epochs if e['after']<=2]
            changed=[e for e in epochs if e['after']!=e['before']]
            directions=[1 if e['after']>e['before'] else -1 for e in changed]
            sequence_rows.append(dict(**{k:v for k,v in s.items() if not isinstance(v,(dict,list))},source_log=source,
                requests=requests,iops=requests*1e9/s['work_ns'],work_s=s['work_ns']/1e9,
                e2e_p99_ms=combined['p99_ns']/1e6,e2e_mean_ms=combined['mean_ns']/1e6,
                pressure_p99_ms=pressure['e2e_derived']['p99_ns']/1e6,
                peer_max_gap_ms=max(p['peer_max_gap_ns'] for p in phases)/1e6,
                monitor_ms=sum(p['monitor_ns'] for p in phases)/1e6,
                monitor_fraction=sum(p['monitor_ns'] for p in phases)/s['work_ns'],
                policy_ms=sum(e['policy_ns'] for e in epochs)/1e6,
                increases=sum(e['after']>e['before'] for e in epochs),decreases=sum(e['after']<e['before'] for e in epochs),
                reversals=sum(a!=b for a,b in zip(directions,directions[1:])),
                probe_rollbacks=sum(e['reason']==6 and e['after']<e['before'] for e in epochs),
                pressure_decreases=sum(e['reason']==7 and e['after']<e['before'] for e in epochs),
                pressure_start_window=pressure['window_start'],pressure_end_window=pressure['window_end'],
                pressure_settle_ms=0 if pressure['window_start']<=2 else min(settled) if settled else None,
                burst_first_growth_ms=0 if burst['window_start']>1 else min(growth) if growth else None))
    write_csv(output/'phases.csv',phase_rows);write_csv(output/'epochs.csv',epoch_rows);write_csv(output/'sequences.csv',sequence_rows)
    evaluated=[r for r in sequence_rows if r['stage']==2]
    metrics=['iops','work_s','e2e_p99_ms','pressure_p99_ms','peer_max_gap_ms','monitor_ms','monitor_fraction','policy_ms','increases','decreases','reversals','probe_rollbacks','pressure_decreases']
    summaries=[]
    for mode in MODES:
        rows=[r for r in evaluated if r['mode']==mode]
        if sorted(r['repetition'] for r in rows)!=list(range(1,6)):raise ValueError('incomplete S5 held-out repetitions')
        summaries.append(dict(mode=mode,label=LABELS[mode],**{k:distribution([r[k] for r in rows]) for k in metrics}))
    (output/'summary.json').write_text(json.dumps(summaries,indent=2)+'\n',encoding='utf-8')
    flat=[]
    for s in summaries:
        row=dict(mode=s['mode'],label=s['label'])
        for name in metrics:row.update({name+'_'+k:v for k,v in s[name].items()})
        flat.append(row)
    write_csv(output/'summary.csv',flat)
    selected=review['frozen']['selected_fixed_window'];pairs=[]
    for rep in range(1,6):
        rows={r['mode']:r for r in evaluated if r['repetition']==rep}
        best=min((1,2,4,8),key=lambda m:rows[m]['work_s'])
        pairs.append(dict(repetition=rep,monitor_vs_fixed2_iops=rows[10]['iops']/rows[2]['iops'],
            monitor_time_penalty_percent=(rows[10]['work_s']/rows[2]['work_s']-1)*100,
            adaptive_vs_fixed2_iops=rows[11]['iops']/rows[2]['iops'],
            adaptive_vs_training_fixed_iops=rows[11]['iops']/rows[selected]['iops'],
            training_selected_window=selected,posthoc_best_window=best,
            adaptive_vs_posthoc_oracle_iops=rows[11]['iops']/rows[best]['iops']))
    write_csv(output/'paired.csv',pairs)
    (output/'paired-summary.json').write_text(json.dumps({k:distribution([r[k] for r in pairs]) for k in
        ('monitor_vs_fixed2_iops','monitor_time_penalty_percent','adaptive_vs_fixed2_iops','adaptive_vs_training_fixed_iops','adaptive_vs_posthoc_oracle_iops')},indent=2)+'\n',encoding='utf-8')
    plt.rcParams.update({'font.size':10,'axes.grid':True,'grid.alpha':0.2,'figure.dpi':140})
    figures=[]
    def save(fig,name):
        for extension in ('png','svg'):
            path=output/f'{name}.{extension}';fig.savefig(path);figures.append(path.name)
        plt.close(fig)
    fig,axes=plt.subplots(1,2,figsize=(11,4),layout='constrained')
    for ax,metric,label in zip(axes,('iops','e2e_p99_ms'),('Completed requests / work second','Combined end-to-end P99 (ms)')):
        center=[s[metric]['median'] for s in summaries]
        errors=[[s[metric]['median']-s[metric]['q1'] for s in summaries],[s[metric]['q3']-s[metric]['median'] for s in summaries]]
        ax.bar(range(6),center,yerr=errors,capsize=4,color=['tab:gray']*4+['tab:orange','tab:blue'])
        ax.set(xticks=range(6),xticklabels=[LABELS[m] for m in MODES],ylabel=label);ax.tick_params(axis='x',rotation=25)
    save(fig,'policy-comparison')
    example=[e for e in epoch_rows if e['stage']==2 and e['repetition']==1 and e['mode']==11]
    phases=[p for p in phase_rows if p['stage']==2 and p['repetition']==1 and p['mode']==11]
    offsets={};elapsed=0
    for p in phases:offsets[p['position']]=elapsed;elapsed+=p['wall_s']
    x=[offsets[e['position']]+e['end_ns']/1e9 for e in example]
    fig,axes=plt.subplots(4,1,figsize=(11,9),sharex=True,layout='constrained')
    axes[0].step([0,*x],[phases[0]['window_start'],*[e['after'] for e in example]],where='post',marker='.',label='Actual producer window')
    axes[0].set(yticks=[1,2,4,8],ylabel='Window W');axes[0].legend(loc='upper right')
    axes[1].plot(x,[e['iops'] for e in example],marker='.',label='Completed / interval');axes[1].set_ylabel('Interval IOPS')
    axes[2].plot(x,[e['p99_ms'] for e in example],alpha=0.45)
    for valid,color,marker,label in [(True,'tab:blue','o','Sufficient sample'),(False,'gray','x','Short or small sample')]:
        points=[(t,e['p99_ms']) for t,e in zip(x,example) if e['valid_samples']==valid and e['p99_ms'] is not None]
        if points:axes[2].scatter([p[0] for p in points],[p[1] for p in points],s=14,color=color,marker=marker,label=label)
    axes[2].axhline(review['frozen']['latency_goal_ns']/1e6,color='tab:red',linestyle='--',label='Frozen target')
    axes[2].set_ylabel('P99 (ms)');axes[2].legend(loc='upper left',fontsize=8)
    axes[3].plot(x,[e['dma_kib'] for e in example],marker='.')
    axes[3].axhline(32,color='tab:red',linestyle='--');axes[3].set(ylabel='Observed DMA (KiB)',xlabel='Accumulated measured work time (s); interphase setup excluded')
    for p in phases:
        begin=offsets[p['position']];end=begin+p['wall_s']
        for ax in axes:ax.axvline(begin,color='gray',alpha=0.4)
        axes[0].text((begin+end)/2,1.02,PHASES[p['phase']],ha='center',transform=axes[0].get_xaxis_transform(),fontsize=9)
        if p['phase']==3:
            for ax in axes:ax.axvspan(begin,end,color='gray',alpha=0.1)
    fig.suptitle('Adaptive held-out repetition 1; all five repetitions exported')
    save(fig,'feedback-timeseries')
    fig,axes=plt.subplots(1,2,figsize=(10,4),layout='constrained')
    for key,label in [('monitor_vs_fixed2_iops','Monitor W2 / fixed W2'),('adaptive_vs_fixed2_iops','Adaptive / fixed W2')]:
        axes[0].plot(range(1,6),[r[key] for r in pairs],marker='o',label=label)
    axes[0].axhline(1,color='gray',linestyle='--');axes[0].set(xlabel='Independent held-out repetition',ylabel='Paired IOPS ratio',xticks=range(1,6));axes[0].legend(fontsize=8)
    for mode in (10,11):axes[1].plot(range(1,6),[next(r for r in evaluated if r['mode']==mode and r['repetition']==rep)['monitor_fraction']*100 for rep in range(1,6)],marker='o',label=LABELS[mode])
    axes[1].set(xlabel='Independent held-out repetition',ylabel='Timed sampling cost / measured work (%)',xticks=range(1,6));axes[1].legend()
    save(fig,'monitoring-cost')
    digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    names=['raw-runs.json','phases.csv','epochs.csv','sequences.csv','summary.json','summary.csv','paired.csv','paired-summary.json',*figures]
    manifest=dict(stage='S5',review_sha256=digest(evidence/'review.json'),analyzer_sha256=digest(Path(__file__)),
        source_evidence=str(evidence.resolve()),figures=figures,frozen=review['frozen'],training_boots=3,evaluation_boots=5,
        evaluation_sequences=30,evaluation_requests=review['evaluation_requests'],
        statistical_unit='independent boot; median, inclusive IQR, min/max and MAD over five repetitions',
        timeline='sum of measured phase work time; setup and deferred printing excluded; example repetition fixed to 1',
        overhead='paired monitor/fixed comparison plus timed entered sampler body; per-request checks and extra histogram recording excluded from body timer; fixed path reserves the same experimental storage',
        outputs_sha256={name:digest(output/name) for name in names})
    (output/'analysis.json').write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
    return manifest


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('evidence',type=Path);parser.add_argument('--output',type=Path,default=Path(__file__).resolve().parents[1]/'s5/analysis');args=parser.parse_args()
    print(json.dumps(analyze(args.evidence,args.output),indent=2))
