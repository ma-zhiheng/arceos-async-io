"""Export traceable S4 tables and figures from independently reviewed measurements."""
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
from matplotlib.ticker import NullLocator

LABELS = ['Normalized sync W1','Async W1','Async W2','Async W4','Async W8']
SCENARIOS = ['Sequential 64 KiB','Random 4 KiB','Random 4 KiB + compute','Random 4 KiB, DMA cap 8 KiB']


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    q1,_,q3 = statistics.quantiles(ordered,n=4,method='inclusive')
    center = statistics.median(ordered)
    return dict(median=center,q1=q1,q3=q3,min=min(ordered),max=max(ordered),
        mad=statistics.median(abs(x-center) for x in ordered))


def flatten(row: dict) -> dict:
    result = {k:v for k,v in row.items() if not isinstance(v,(dict,list))}
    for name in ('e2e','admission','completion'):
        result.update({name+'_'+k:v for k,v in row[name+'_derived'].items()})
    result['dma_peak_kib'] = row['dma_peak']/1024 if row['dma_peak'] is not None else None
    result['retirement_ms'] = row['retirement_ns']/1e6 if row['retirement_ns'] is not None else None
    result['e2e_p99_us'] = row['e2e_derived']['p99_ns']/1000
    for name in ('e2e', 'admission', 'completion'):
        for metric in ('mean', 'p50', 'p95', 'p99', 'max'):
            value = row[name+'_derived'][metric+'_ns'] if row[name+'_derived']['count'] else None
            result[name+'_'+metric+'_us'] = value/1000 if value is not None else None
    result['peer_max_gap_ms'] = row['peer_max_gap_ns']/1e6
    result['mean_logical_outstanding'] = row['e2e']['sum']/row['wall_ns']
    result['mean_admission_population'] = row['admission']['sum']/row['wall_ns'] if row['backend'] else None
    result['mean_completion_population'] = row['completion']['sum']/row['wall_ns'] if row['backend'] else None
    result['io_iops'] = row['requests']*1e9/row['io_finish_ns']
    result['io_mib_s'] = row['requests']*row['bytes']*1e9/row['io_finish_ns']/1048576
    result['io_finish_s'] = row['io_finish_ns']/1e9
    result['wall_s'] = row['wall_ns']/1e9
    result['qemu_rss_mib'] = row['qemu_rss_kib']/1024
    result['polls_per_request'] = row['polls']/row['requests'] if row['polls'] is not None else None
    result['wakes_per_request'] = row['wakes']/row['requests'] if row['wakes'] is not None else None
    result['peer_io_fraction'] = row['peer_during_io']/row['peer_target'] if row['peer_target'] else None
    return result


def analyze(evidence: Path, output: Path) -> dict:
    review = json.loads((evidence/'review.json').read_text(encoding='utf-8'))
    if review['status'] != 'passed':
        raise ValueError('independent evidence review must pass first')
    output.mkdir(parents=True,exist_ok=True)
    rows = [flatten(row) for row in review['rows']]
    fields = sorted({key for row in rows for key in row})
    with (output/'observations.csv').open('w',encoding='utf-8',newline='') as stream:
        writer = csv.DictWriter(stream,fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    (output/'raw-cases.json').write_text(json.dumps(review['rows'],indent=2)+'\n',encoding='utf-8')
    confirmed = [r for r in rows if r['phase'] == 2]
    summaries = []
    metrics = ('mib_s','iops','io_iops','io_mib_s','mean_logical_outstanding','mean_admission_population','mean_completion_population','retirement_ms','e2e_p99_us','dma_peak_kib','peer_during_io','peer_max_gap_ms','wall_s','io_finish_s','sampled_heap','qemu_rss_mib')
    metrics += tuple(name+'_'+metric+'_us' for name in ('e2e', 'admission', 'completion')
                     for metric in ('mean', 'p50', 'p95', 'p99', 'max')
                     if name+'_'+metric+'_us' not in metrics)
    metrics += ('requests_peak','waiters_peak','polls_per_request','wakes_per_request','peer_io_fraction')
    for backend,case in sorted({(r['backend'],r['case']) for r in confirmed}):
        group = [r for r in confirmed if (r['backend'],r['case']) == (backend,case)]
        if sorted(r['repetition'] for r in group) != [1,2,3,4,5]:
            raise ValueError('missing independent confirmation repetition')
        summary = dict(backend=backend,case=case,scenario=SCENARIOS[case//5],
            label=LABELS[case%5] if backend else 'Original sync',repetitions=5)
        for metric in metrics:
            values = [r[metric] for r in group if r[metric] is not None]
            summary[metric] = distribution(values) if values else None
        summaries.append(summary)
    (output/'summary.json').write_text(json.dumps(summaries,indent=2)+'\n',encoding='utf-8')
    flat_summary = []
    for s in summaries:
        r = {k:v for k,v in s.items() if not isinstance(v,(dict,type(None)))}
        for metric in metrics:
            if s[metric]:
                r.update({metric+'_'+k:v for k,v in s[metric].items()})
        flat_summary.append(r)
    with (output/'summary.csv').open('w',encoding='utf-8',newline='') as stream:
        writer = csv.DictWriter(stream,fieldnames=sorted({k for r in flat_summary for k in r}))
        writer.writeheader();writer.writerows(flat_summary)
    plt.rcParams.update({'font.size':10,'axes.grid':True,'grid.alpha':0.2,'figure.dpi':140})
    figures = []
    for metric,ylabel,filename,scale in [('iops','Completed requests / second','window-throughput',1),
            ('e2e_p99_us','P99 end-to-end latency (ms)','window-tail-latency',0.001),
            ('dma_peak_kib','Peak DMA reservation (KiB)','window-memory',1)]:
        fig,axes = plt.subplots(1,3,figsize=(13,3.8),layout='constrained')
        for ax,scenario in zip(axes,(1,2,3)):
            group = [s for s in summaries if s['backend']==1 and s['case']//5==scenario]
            async_group = sorted([s for s in group if s['case']%5>0],key=lambda s:s['case'])
            centers = [s[metric]['median']*scale for s in async_group]
            low = [(s[metric]['median']-s[metric]['q1'])*scale for s in async_group]
            high = [(s[metric]['q3']-s[metric]['median'])*scale for s in async_group]
            ax.errorbar([1,2,4,8],centers,yerr=[low,high],marker='o',capsize=4,label='Async: median and IQR')
            baseline = next(s for s in group if s['case']%5==0)
            ax.axhline(baseline[metric]['median']*scale,color='tab:orange',linestyle='--',label='Normalized sync W1')
            ax.axhspan(baseline[metric]['q1']*scale,baseline[metric]['q3']*scale,color='tab:orange',alpha=0.12)
            ax.set(xscale='log',xticks=[1,2,4,8],xticklabels=['1','2','4','8'],xlabel='Resource-live batch window W',title=SCENARIOS[scenario])
            ax.xaxis.set_minor_locator(NullLocator())
            ax.set_ylabel(ylabel)
        axes[0].legend(fontsize=8)
        for suffix in ('png','svg'):
            path = output/f'{filename}.{suffix}';fig.savefig(path);figures.append(path.name)
        plt.close(fig)
    compute = [s for s in summaries if s['backend']==1 and s['case']//5==2]
    fig,axes = plt.subplots(1,2,figsize=(10,3.8),layout='constrained')
    for ax,metric,label in zip(axes,('peer_during_io','peer_max_gap_ms'),('Compute chunks during logical I/O','Maximum compute progress gap (ms)')):
        centers = [s[metric]['median'] for s in compute]
        low=[s[metric]['median']-s[metric]['q1'] for s in compute]
        high=[s[metric]['q3']-s[metric]['median'] for s in compute]
        ax.bar(range(5),centers,yerr=[low,high],capsize=4,color=['tab:orange',*['tab:blue']*4])
        ax.set(xticks=range(5),xticklabels=['Sync W1','Async W1','Async W2','Async W4','Async W8'],ylabel=label)
        ax.tick_params(axis='x',rotation=20)
    for suffix in ('png','svg'):
        path=output/f'compute-progress.{suffix}';fig.savefig(path);figures.append(path.name)
    plt.close(fig)
    comparisons = []
    for scenario in range(4):
        group = [s for s in summaries if s['backend']==1 and s['case']//5==scenario]
        baseline = next(s for s in group if s['case']%5==0)
        for item in group:
            if item['case']%5==0:continue
            ratios, async_ratios, observations = [], [], []
            for rep in range(1,6):
                a=next(r for r in confirmed if r['backend']==1 and r['case']==baseline['case'] and r['repetition']==rep)
                b=next(r for r in confirmed if r['backend']==1 and r['case']==item['case'] and r['repetition']==rep)
                async_w1=next(r for r in confirmed if r['backend']==1 and r['case']==scenario*5+1 and r['repetition']==rep)
                ratios.append(b['iops']/a['iops'])
                async_ratios.append(b['iops']/async_w1['iops'])
                observations.append(dict(repetition=rep,versus_sync_w1=ratios[-1],versus_async_w1=async_ratios[-1]))
            comparisons.append(dict(scenario=scenario,case=item['case'],comparison='completion interface at equal W' if item['case']%5==1 else 'window plus scheduling',
                paired_iops_ratio=distribution(ratios),paired_async_w1_iops_ratio=distribution(async_ratios),observations=observations))
    (output/'comparisons.json').write_text(json.dumps(comparisons,indent=2)+'\n',encoding='utf-8')
    digest = lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
    manifest=dict(evidence=str(evidence.resolve()),review='review.json',figures=figures,confirmed_configurations=len(summaries),
        review_sha256=digest(evidence/'review.json'),analyzer_sha256=digest(Path(__file__)),
        outputs_sha256={name:digest(output/name) for name in ('observations.csv','raw-cases.json','summary.json','summary.csv','comparisons.json',*figures)},
        fixed_workload=dict(producers=1,batch_requests=1,compute_chunks_per_request=4,compute_operations_per_chunk=1024,
            dataset_bytes=16777216,host_cache='writeback',vcpus=1,guest_memory_mib=256),
        repetition_summary='median, inclusive IQR, min/max, median absolute deviation; five boots',
        percentile_summary='nearest rank bin upper bounds, <=3.125% bin width for populated high exponents',
        confirmation_requests=sum(r['requests'] for r in confirmed),
        confirmation_bytes=sum(r['requests']*r['bytes'] for r in confirmed),screening_separate=True)
    (output/'analysis.json').write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
    return manifest


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence',type=Path)
    parser.add_argument('--output',type=Path,default=Path(__file__).resolve().parents[1]/'s4/analysis')
    args=parser.parse_args()
    print(json.dumps(analyze(args.evidence,args.output),indent=2))
