"""Reject corrupted latency evidence rather than silently drawing a graph."""
import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from s1_evidence import EvidenceError
from s4_evidence import histogram, validate_log


class HistogramEvidence(unittest.TestCase):
    def test_rank_reconstruction_and_corruption_rejection(self):
        # The actual observations are 0, 1, 2; low exponents have exact bins.
        valid = dict(count=3,sum=3,max=2,bins=[[0,1],[1,1],[33,1]])
        observed = histogram(valid,3)
        self.assertEqual(observed['p50_ns'],1)
        self.assertEqual(observed['p99_ns'],2)
        for change in (dict(count=2),dict(sum=100),dict(max=10),dict(bins=[[0,1],[1,2],[1,1]])):
            broken = copy.deepcopy(valid)
            broken.update(change)
            with self.assertRaises(EvidenceError):
                histogram(broken,3)

    def test_application_accounting_failure_reaches_the_evidence_gate(self):
        row = dict(phase=0,repetition=1,backend=1,case=6,requests=128,bytes=4096,window=1,
            quota_limit=1048576,blocking=False,compute=False,errors=0,failed=0,inflight_end=0,
            device_reads=128,device_read_sectors=1024,device_writes=0,device_failures=0,
            device_inflight_end=0,wall_ns=10000,io_finish_ns=9000,dma_peak=4096,
            requests_peak=1,waiters_peak=0,quota_end=0,retirement_ns=10,retirement_yields=0,peer_target=0,peer_chunks=0,
            peer_during_io=0,peer_checksum=0,peer_max_gap_ns=0)
        row['e2e'] = dict(count=128,sum=256,max=2,p50=2,p95=2,p99=2,bins=[[33,128]])
        row['admission'] = dict(count=128,sum=128,max=1,p50=1,p95=1,p99=1,bins=[[1,128]])
        row['completion'] = copy.deepcopy(row['admission'])
        def log(value):
            return 'S4_SCHEMA version=2 retirement=1\nS4_RETIRE_PROBE held=4096 yields=1 final_bytes=0 final_requests=0\nS4_CONFIG phase=0 repetition=1 backend=1 axtest=0 warm=32 measured=128\nS4_CASE '+json.dumps(value)+'\nS4_PASS\n'
        self.assertEqual(len(validate_log(log(row),0,1,1)),1)
        for change in (dict(device_reads=127),dict(quota_end=4096),dict(peer_chunks=1)):
            broken = copy.deepcopy(row)
            broken.update(change)
            with self.assertRaises(EvidenceError):
                validate_log(log(broken),0,1,1)


if __name__ == '__main__':
    unittest.main()
