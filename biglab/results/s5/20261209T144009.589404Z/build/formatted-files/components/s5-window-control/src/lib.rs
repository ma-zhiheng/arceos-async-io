//! Allocation-free feedback policy. It never owns or releases I/O resources.
#![no_std]

#[derive(Clone, Copy, Debug)]
pub struct Config {
    pub period_ns: u64,
    pub min_samples: u64,
    pub latency_goal_ns: u64,
    pub peer_gap_goal_ns: u64,
    pub minimum_gain_permille: u64,
}

impl Config {
    pub fn valid(self) -> bool {
        self.period_ns > 0
            && self.min_samples > 0
            && self.latency_goal_ns > 0
            && self.peer_gap_goal_ns > 0
            && self.minimum_gain_permille <= 500
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Observation {
    pub elapsed_ns: u64,
    pub samples: u64,
    pub p99_ns: u64,
    pub admission_mean_ns: u64,
    pub completion_mean_ns: u64,
    pub peer_gap_ns: u64,
    pub dma_peak_bytes: usize,
    pub dma_limit_bytes: usize,
    /// Sum of completed logical request lifetimes in this observation interval.
    /// It may exceed elapsed time when requests overlap; this is not CPU usage.
    pub logical_ns: u128,
    pub backlog: bool,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u8)]
pub enum Reason {
    Period       = 0,
    Insufficient = 1,
    Cooldown     = 2,
    Healthy      = 3,
    ProbeUp      = 4,
    Gain         = 5,
    NoGain       = 6,
    Quota        = 7,
    Latency      = 8,
    Peer         = 9,
    Sparse       = 10,
    Saturated    = 11,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Decision {
    pub before: usize,
    pub after: usize,
    pub reason: Reason,
}

#[derive(Clone, Copy)]
struct Probe {
    prior: usize,
    baseline_rate: u64,
    observations_left: u8,
}

pub struct Controller {
    config: Config,
    window: usize,
    cooldown: u8,
    healthy: u8,
    bad: u8,
    sparse: u8,
    retry_pause: u8,
    probe: Option<Probe>,
}

impl Controller {
    pub fn new(config: Config, window: usize) -> Option<Self> {
        if !config.valid() || ![1, 2, 4, 8].contains(&window) {
            return None;
        }
        Some(Self {
            config,
            window,
            cooldown: 0,
            healthy: 0,
            bad: 0,
            sparse: 0,
            retry_pause: 0,
            probe: None,
        })
    }

    pub fn window(&self) -> usize {
        self.window
    }

    fn decision(&self, before: usize, reason: Reason) -> Decision {
        Decision {
            before,
            after: self.window,
            reason,
        }
    }

    fn reduce(&mut self, before: usize, reason: Reason) -> Decision {
        self.window = (self.window / 2).max(1);
        self.cooldown = 2;
        self.healthy = 0;
        self.bad = 0;
        self.sparse = 0;
        self.probe = None;
        self.decision(before, reason)
    }

    pub fn observe(&mut self, value: Observation) -> Decision {
        let before = self.window;
        if value.elapsed_ns < self.config.period_ns
            || value.dma_limit_bytes == 0
            || value.dma_peak_bytes > value.dma_limit_bytes
        {
            return self.decision(before, Reason::Period);
        }
        // Demand density is meaningful even when too few completions exist to
        // estimate P99. It does not turn a small sample into a latency claim.
        if !value.backlog && value.logical_ns * 4 < u128::from(value.elapsed_ns) {
            self.sparse = self.sparse.saturating_add(1);
            if self.sparse >= 2 && self.window > 1 {
                return self.reduce(before, Reason::Sparse);
            }
        } else {
            self.sparse = 0;
        }
        if value.samples < self.config.min_samples {
            return self.decision(before, Reason::Insufficient);
        }
        let saturated =
            value.dma_peak_bytes.saturating_mul(10) >= value.dma_limit_bytes.saturating_mul(9);
        let pressure = saturated && value.admission_mean_ns > value.completion_mean_ns / 2;
        let violation = if pressure {
            Some(Reason::Quota)
        } else if value.p99_ns > self.config.latency_goal_ns {
            Some(Reason::Latency)
        } else if value.peer_gap_ns > self.config.peer_gap_goal_ns {
            Some(Reason::Peer)
        } else {
            None
        };
        if let Some(reason) = violation {
            self.healthy = 0;
            self.bad = self.bad.saturating_add(1);
            if self.bad >= 2 && self.window > 1 {
                return self.reduce(before, reason);
            }
            return self.decision(before, reason);
        }
        self.bad = 0;
        if self.cooldown != 0 {
            self.cooldown -= 1;
            return self.decision(before, Reason::Cooldown);
        }
        let rate =
            (u128::from(value.samples) * 1_000_000_000 / u128::from(value.elapsed_ns)) as u64;
        if let Some(mut probe) = self.probe {
            probe.observations_left -= 1;
            if probe.observations_left != 0 {
                self.probe = Some(probe);
                return self.decision(before, Reason::Healthy);
            }
            self.probe = None;
            if u128::from(rate) * 1000
                <= u128::from(probe.baseline_rate)
                    * u128::from(1000 + self.config.minimum_gain_permille)
            {
                self.window = probe.prior;
                self.cooldown = 2;
                self.retry_pause = 4;
                self.healthy = 0;
                return self.decision(before, Reason::NoGain);
            }
            self.cooldown = 2;
            self.healthy = 0;
            return self.decision(before, Reason::Gain);
        }
        if self.retry_pause != 0 {
            self.retry_pause -= 1;
            return self.decision(before, Reason::Cooldown);
        }
        if saturated {
            self.healthy = 0;
            return self.decision(before, Reason::Saturated);
        }
        if value.backlog && self.window < 8 {
            self.healthy = self.healthy.saturating_add(1);
            if self.healthy >= 2 {
                self.window *= 2;
                self.healthy = 0;
                self.cooldown = 2;
                self.probe = Some(Probe {
                    prior: before,
                    baseline_rate: rate,
                    observations_left: 2,
                });
                return self.decision(before, Reason::ProbeUp);
            }
        } else {
            self.healthy = 0;
        }
        self.decision(before, Reason::Healthy)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn config() -> Config {
        Config {
            period_ns: 500_000_000,
            min_samples: 64,
            latency_goal_ns: 20_000_000,
            peer_gap_goal_ns: 30_000_000,
            minimum_gain_permille: 100,
        }
    }
    fn healthy() -> Observation {
        Observation {
            elapsed_ns: 500_000_000,
            samples: 200,
            p99_ns: 5_000_000,
            admission_mean_ns: 100_000,
            completion_mean_ns: 2_000_000,
            peer_gap_ns: 0,
            dma_peak_bytes: 4096,
            dma_limit_bytes: 32768,
            logical_ns: 400_000_000,
            backlog: true,
        }
    }
    #[test]
    fn rejects_invalid_configuration_and_keeps_all_windows_legal() {
        assert!(Controller::new(config(), 3).is_none());
        assert!(
            Controller::new(
                Config {
                    period_ns: 0,
                    ..config()
                },
                1
            )
            .is_none()
        );
        let mut c = Controller::new(config(), 1).unwrap();
        for n in 0..1000 {
            let mut v = healthy();
            v.samples += n % 37;
            if n % 5 == 0 {
                v.p99_ns = 40_000_000;
            }
            assert!([1, 2, 4, 8].contains(&c.observe(v).after));
        }
    }
    #[test]
    fn insufficient_samples_do_not_fake_latency_evidence() {
        let mut c = Controller::new(config(), 8).unwrap();
        let mut v = healthy();
        v.samples = 2;
        v.p99_ns = 100_000_000;
        for _ in 0..20 {
            assert_eq!(c.observe(v).reason, Reason::Insufficient);
        }
        assert_eq!(c.window(), 8);
    }
    #[test]
    fn sustained_pressure_reduces_without_accepting_one_spike() {
        let mut c = Controller::new(config(), 8).unwrap();
        let mut v = healthy();
        v.dma_peak_bytes = 32768;
        v.admission_mean_ns = 8_000_000;
        assert_eq!(c.observe(v).after, 8);
        let decision = c.observe(v);
        assert_eq!((decision.after, decision.reason), (4, Reason::Quota));
        assert_eq!(c.observe(v).after, 4);
        assert_eq!(c.observe(v).after, 2);
    }
    #[test]
    fn no_gain_probe_rolls_back_and_obeys_cooldown() {
        let mut c = Controller::new(config(), 1).unwrap();
        let v = healthy();
        assert_eq!(c.observe(v).after, 1);
        assert_eq!(c.observe(v).reason, Reason::ProbeUp);
        assert_eq!(c.observe(v).reason, Reason::Cooldown);
        assert_eq!(c.observe(v).reason, Reason::Cooldown);
        assert_eq!(c.observe(v).after, 2);
        let d = c.observe(v);
        assert_eq!((d.after, d.reason), (1, Reason::NoGain));
        for _ in 0..6 {
            assert_eq!(c.observe(v).after, 1);
        }
    }
    #[test]
    fn throughput_gain_is_kept_and_sparse_demand_releases_window() {
        let mut c = Controller::new(config(), 1).unwrap();
        let v = healthy();
        c.observe(v);
        c.observe(v);
        c.observe(v);
        c.observe(v);
        let faster = Observation { samples: 400, ..v };
        c.observe(faster);
        assert_eq!(c.observe(faster).reason, Reason::Gain);
        assert_eq!(c.window(), 2);
        let sparse = Observation {
            samples: 20,
            logical_ns: 1_000_000,
            backlog: false,
            ..v
        };
        assert_eq!(c.observe(sparse).after, 2);
        assert_eq!(c.observe(sparse).reason, Reason::Sparse);
        assert_eq!(c.window(), 1);
    }
    #[test]
    fn latency_and_peer_limits_work_and_saturated_memory_blocks_growth() {
        for peer in [false, true] {
            let mut c = Controller::new(config(), 4).unwrap();
            let mut v = healthy();
            if peer {
                v.peer_gap_ns = 50_000_000;
            } else {
                v.p99_ns = 50_000_000;
            }
            c.observe(v);
            let d = c.observe(v);
            assert_eq!(d.after, 2);
            assert_eq!(d.reason, if peer { Reason::Peer } else { Reason::Latency });
        }
        let mut c = Controller::new(config(), 2).unwrap();
        let v = Observation {
            dma_peak_bytes: 32768,
            ..healthy()
        };
        for _ in 0..20 {
            assert_eq!(c.observe(v).reason, Reason::Saturated);
        }
    }
}
