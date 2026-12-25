# Human Browser Input — Mathematical Specification & Statistical Verification

Channel-agnostic reference formulas matching `oone_browser.core.input_cadence` and `oone_browser.core.human_input`.

## 1. Minimum-Jerk Trajectory Parameterization

For `n` pointer samples (`n = clamp(6, 16, floor(dist / 60) + randint(5, 8))`) at uniform phase `u_i = i / n`:

$$p(u) = 10u^3 - 15u^4 + 6u^5$$

- Velocity derivative $p'(u) = 30u^2(1 - u)^2$ is strictly bell-shaped ($p'(0) = p'(1) = 0$, peak at $u = 0.5$).
- Control points $C_1, C_2$ offset along normal $\vec{n} = (-dy/d, dx/d)$ with `spread = clamp(6, 84, d * U(0.10, 0.20))`, `sign2 = sign1` (p=0.60, single arc) or `-sign1` (p=0.40, asymmetric S-curve).
- Long-move overshoot: only when `dist >= 140 px` (p=0.25), offset target by `2.5–8.5 px` forward + `±2 px` lateral, then append midpoint and exact final target.

## 2. Log-Normal Sampler

Given target median $m$ and log-space spread $\sigma$, clamp to $[lo, hi]$:

$$\Delta t = \operatorname{clamp}\!\left(lo,\; hi,\; \exp(\ln m + \sigma Z)\right), \quad Z \sim \mathcal{N}(0, 1)$$

Because $\mathbb{E}[\exp(\mu + \sigma Z)] = m \cdot e^{\sigma^2 / 2} > m$, every timing distribution naturally exhibits the right-skewed tail characteristic of human motor execution.

## 3. Recommended Parameter Table

| Event | Distribution | Median | $\sigma$ | Clamp Range |
| :--- | :--- | :---: | :---: | :---: |
| Pointer ramp-up (`p <= 0.16`) | Log-normal | `5.5 ms` | `0.28` | `2.5 – 13 ms` |
| Pointer mid-stroke (`0.16 < p < 0.78`) | Log-normal | `3.6 ms` | `0.25` | `1.8 – 8.5 ms` |
| Pointer final approach (`p >= 0.78`) | Log-normal | `8.5 ms` | `0.30` | `4.0 – 18 ms` |
| Pre-click hover dwell | Log-normal | `36 ms` | `0.35` | `18 – 115 ms` |
| Mouse button hold (`down -> up`) | Truncated Gaussian | `54 ms` | — | `30 – 78 ms` |
| Lowercase keystroke IKI | Log-normal | `35 ms` | `0.34` | `15 – 105 ms` |
| Space keystroke IKI | Log-normal | `48 ms` | `0.32` | `22 – 130 ms` |
| Uppercase / digit / class switch IKI | Log-normal | `64 ms` | `0.35` | `28 – 175 ms` |
| Punctuation IKI (`, . ? ! ; :`) | Log-normal | `105 ms` | `0.36` | `52 – 260 ms` |
| Paragraph breath pause (every 75–115 chars) | Truncated Gaussian | `385 ms` | — | `220 – 580 ms` |

## 4. Automated Statistical Acceptance Gates

Any driver implementing this skill should pass these distribution checks on deterministic seed runs:
1. **Click scatter (n=200 on 140×42 box)**: `non_center_ratio >= 0.80`, `unique_points >= 195`, `100%` within safe inner `±25%` box.
2. **Mouse trajectory (n=60 short 80px + n=60 long 450px)**: `short_move_overshoot_count == 0`, `long_move_overshoot_count > 0`, `bell_curve_pass_ratio >= 0.90` (middle-third segment distance > `1.4×` edge segment distance).
3. **Typing cadence (n>=400 mixed text)**: `mean_ms > median_ms` (right-skewed log-normal) AND `punct_median_ms > upper_or_digit_median_ms > lower_median_ms`.
