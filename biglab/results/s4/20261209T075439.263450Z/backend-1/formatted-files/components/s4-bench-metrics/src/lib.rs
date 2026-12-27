//! Fixed-storage nanosecond histograms shared by both S4 benchmark backends.
#![no_std]

/// One zero bin and 32 subdivisions of each of the 64 binary exponents.
pub const BINS: usize = 2049;

/// Bounded histogram; reported quantiles are inclusive bin upper bounds.
pub struct Histogram {
    bins: [u64; BINS],
    count: u64,
    sum: u128,
    max: u64,
}

impl Default for Histogram {
    fn default() -> Self {
        Self {
            bins: [0; BINS],
            count: 0,
            sum: 0,
            max: 0,
        }
    }
}

impl Histogram {
    /// Records one nanosecond duration without allocation.
    pub fn record(&mut self, value: u64) {
        let index = if value == 0 {
            0
        } else {
            let exponent = 63 - value.leading_zeros() as usize;
            let base = 1u64 << exponent;
            let part = if exponent >= 5 {
                ((value - base) >> (exponent - 5)) as usize
            } else {
                ((value - base) << (5 - exponent)) as usize
            };
            1 + exponent * 32 + part
        };
        self.bins[index] += 1;
        self.count += 1;
        self.sum += u128::from(value);
        self.max = self.max.max(value);
    }

    /// Returns sample count, exact sum in nanoseconds and exact maximum.
    pub fn totals(&self) -> (u64, u128, u64) {
        (self.count, self.sum, self.max)
    }

    /// Returns occupied bin indices and counts in increasing order.
    pub fn occupied(&self) -> impl Iterator<Item = (usize, u64)> + '_ {
        self.bins
            .iter()
            .copied()
            .enumerate()
            .filter(|(_, count)| *count != 0)
    }

    /// Inclusive integer upper bound of a valid bin; zero has its own bin.
    pub fn upper(index: usize) -> u64 {
        assert!(index < BINS);
        if index == 0 {
            return 0;
        }
        let exponent = (index - 1) / 32;
        let part = (index - 1) % 32;
        let base = 1u128 << exponent;
        let end = base + (base * (part + 1) as u128).div_ceil(32) - 1;
        end.min(u128::from(u64::MAX)) as u64
    }

    /// Nearest-rank quantile, bounded above by the containing bin edge.
    pub fn percentile(&self, percent: u64) -> Option<u64> {
        assert!((1..=100).contains(&percent));
        if self.count == 0 {
            return None;
        }
        let target = (self.count * percent).div_ceil(100);
        let mut seen = 0;
        for (index, count) in self.occupied() {
            seen += count;
            if seen >= target {
                return Some(Self::upper(index));
            }
        }
        unreachable!("the histogram count equals the sum of its bins")
    }
}

#[cfg(test)]
mod tests {
    use super::Histogram;

    #[test]
    fn quantiles_preserve_rank_and_boundaries_without_storing_samples() {
        let mut histogram = Histogram::default();
        assert_eq!(histogram.percentile(99), None);
        for value in 1..=10_000 {
            histogram.record(value);
        }
        assert_eq!(histogram.totals(), (10_000, 50_005_000, 10_000));
        for percent in [1, 50, 95, 99, 100] {
            let rank = percent * 100;
            let observed = histogram.percentile(percent).unwrap();
            assert!(observed >= rank && observed <= rank + rank / 32 + 1);
        }
        let mut edges = Histogram::default();
        edges.record(0);
        for exponent in 0..64 {
            edges.record(1u64 << exponent);
        }
        edges.record(u64::MAX);
        assert_eq!(edges.totals().0, 66);
        assert_eq!(edges.percentile(1), Some(0));
        assert_eq!(edges.percentile(100), Some(u64::MAX));
        assert_eq!(edges.occupied().map(|(_, n)| n).sum::<u64>(), 66);
    }
}
