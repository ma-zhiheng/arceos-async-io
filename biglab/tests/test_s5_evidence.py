"""S5 gates reject unequal work and configuration drift, never invent native runs."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import s5_evidence as evidence
from s1_evidence import EvidenceError


class S5Evidence(unittest.TestCase):
    def setUp(self):
        self.protocol=json.loads((Path(__file__).resolve().parents[1]/'s5/protocol.json').read_text())
        self.config=evidence.configuration(1,1,self.protocol)

    def training_log(self):
        output=['S5_CONFIG '+json.dumps(dict(schema=1,**self.config,axtest=0))]
        for mode in (2,4,8,1):
            work=0
            for position,phase in enumerate((0,1,3,2,4)):
                count=128 if phase==0 else 4096
                h=lambda value:dict(count=count,sum=count*value,max=value,p50=value,p95=value,p99=value,
                    bins=[[1 if value==1 else 33,count]])
                wall=2_560_000_000 if phase==0 else 1_000_000_000;work+=wall
                row=dict(stage=1,repetition=1,mode=mode,position=position,phase=phase,requests=count,bytes=4096,
                    window_start=mode,window_end=mode,wall_ns=wall,io_finish_ns=wall-1,
                    held_bytes=24576 if phase==3 else 0,quota_bytes_end=24576 if phase==3 else 0,
                    quota_requests_end=6 if phase==3 else 0,quota_waiters_end=0,device_reads=count,device_sectors=count*8,
                    errors=0,failed=0,sampled_heap=100000,monitor_ns=0,epochs=0,
                    peer_target=count*16 if phase==2 else 0,peer_chunks=count*16 if phase==2 else 0,
                    peer_checksum=42 if phase==2 else 0,peer_max_gap_ns=1000 if phase==2 else 0,
                    e2e=h(2),admission=h(1),completion=h(1))
                output.append('S5_PHASE '+json.dumps(row))
            output.append('S5_MODE '+json.dumps(dict(stage=1,repetition=1,mode=mode,work_ns=work,elapsed_ns=work+100,
                final_window=mode,dma_peak=32768,quota_end=0,trace_capacity=256,trace_reserved_bytes=4500000)))
        return output+['S5_PASS']

    def test_real_gate_rejects_changed_work_histogram_and_incomplete_boot(self):
        # This fixture tests accounting, not the computational checksum algorithm.
        with patch.object(evidence,'compute_checksum',return_value=42):
            valid=self.training_log();self.assertEqual(len(evidence.validate_log('\n'.join(valid),self.config)['phases']),20)
            for field,value in [('requests',4095),('quota_bytes_end',4096),('window_start',3)]:
                altered=valid.copy();row=json.loads(altered[1][9:]);row[field]=value
                altered[1]='S5_PHASE '+json.dumps(row)
                with self.assertRaises(EvidenceError):evidence.validate_log('\n'.join(altered),self.config)
            with self.assertRaises(EvidenceError):evidence.validate_log('\n'.join(valid[:-1]),self.config)
            altered=valid.copy();row=json.loads(altered[1][9:]);row['e2e']['sum']+=100
            altered[1]='S5_PHASE '+json.dumps(row)
            with self.assertRaises(EvidenceError):evidence.validate_log('\n'.join(altered),self.config)

    def test_policy_probe_cooldown_and_pressure_have_observable_reasons(self):
        cfg=self.config.copy();cfg['min_samples']=64;cfg['latency_goal_ns']=20_000_000
        p=evidence.Policy(cfg)
        observation=dict(elapsed_ns=500_000_000,dma_observed_max=4096,backlog=True,peer_gap_ns=0,
            admission_sum=20_000_000,completion_sum=380_000_000,e2e=dict(count=200,sum=400_000_000,p99=5_000_000))
        self.assertEqual(p.observe(observation),3);self.assertEqual(p.observe(observation),4);self.assertEqual(p.window,2)
        self.assertEqual(p.observe(observation),2);self.assertEqual(p.observe(observation),2)
        self.assertEqual(p.observe(observation),3);self.assertEqual(p.observe(observation),6);self.assertEqual(p.window,1)
        p.window=8
        pressure=copy.deepcopy(observation);pressure.update(dma_observed_max=32768,admission_sum=900_000_000)
        self.assertEqual(p.observe(pressure),7);self.assertEqual(p.window,8)
        self.assertEqual(p.observe(pressure),7);self.assertEqual(p.window,4)

    def test_calibration_is_reproducible_and_configuration_digest_detects_change(self):
        training=[]
        for rep,rate,p99,gap in [(1,900,4_000_000,7_000_000),(2,1000,5_000_000,8_000_000),(3,1100,6_000_000,9_000_000)]:
            training.append(dict(config=dict(stage=1,repetition=rep),phases=[dict(mode=2,phase=1,iops=rate,e2e_derived=dict(p99_ns=p99)),
                dict(mode=2,phase=2,peer_max_gap_ns=gap)],sequences=[dict(mode=m,work_ns={1:40,2:25,4:20,8:21}[m]) for m in (1,2,4,8)]))
        frozen=evidence.calibrate(training,self.protocol)
        self.assertEqual((frozen['latency_goal_ns'],frozen['peer_gap_goal_ns'],frozen['min_samples'],frozen['minimum_gain_permille'],frozen['selected_fixed_window']),
                         (10_000_000,16_000_000,125,200,4))
        a=evidence.configuration(2,1,self.protocol,frozen)
        b=evidence.configuration(2,1,self.protocol,dict(frozen,minimum_gain_permille=201))
        self.assertNotEqual(a['digest'],b['digest']);self.assertNotEqual(a['seed'],self.config['seed'])
        self.assertTrue(evidence.header(a).startswith(evidence.HEADER))


if __name__=='__main__':unittest.main()
