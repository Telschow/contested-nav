# Model assumptions and interface contract

What the simulator and the filter assume, in the units they use. Everything here is
synthetic: the reference is an analytic trajectory, so ground truth is exact, and no
number in this repository is a field measurement. The configuration and result tables
below are checked against the code by `tests/test_model_doc.py`, so a field added
without a row, or a default that changed, fails the build.

Contents: [conventions](#conventions) | [time stepping](#time-stepping-and-data-flow) |
[state vector](#state-vector) | [seeding](#seeding-and-determinism) |
[configuration](#configuration-reference) | [result contract](#result-json-contract) |
[as implemented](#as-implemented-things-a-reader-should-know) | [FMEA-lite](#fmea-lite)

## Conventions

| Item | Convention |
|---|---|
| Units | SI inside the code: metres, seconds, radians. Config keys that end in `_deg` are degrees, `_hz` hertz, `_s` seconds. |
| World frame | Gravity is the constant `(0, 0, +9.80665)` m/s^2 in the world frame (`navkit.types.GRAVITY`). Specific force is `f = R^T (a_world - g)`, and the filter integrates `a_world = R (f - b_a) + g`. |
| Poses | `T_world_body`, a 4x4 matrix. `R` maps body to world. |
| Quaternions | `(w, x, y, z)`, Hamilton product, canonical hemisphere `w >= 0` ([ADR-0004](adr/0004-quaternion-order.md)). At a half turn (`w = 0`) either sign is canonical. |
| Attitude error | `R_true = R Exp(dtheta)`: a perturbation on the body side. Position, velocity and biases are additive errors. |
| Visual measurement | The relative pose `T_prev_cur`: rotation `R_{i-1}^T R_i` and translation `R_{i-1}^T (p_i - p_{i-1})`. "Previous" means the previous visual update, not the previous inertial tick. |
| Time | Seconds as float64. Streams must be non-decreasing in time. |

## Time stepping and data flow

- The filter takes one step per IMU sample. The benchmark generates the IMU at 200 Hz
  (a 5 ms step) from the analytic motion; the reference trajectory itself is sampled at
  `synthetic.rate_hz` (100 Hz).
- Within one IMU tick the order is fixed: propagate with the previous sample's
  measurement, then apply every GNSS fix whose timestamp is at or before the tick, then
  every visual update likewise.
- **There is no latency compensation.** A measurement is applied at the first tick at or
  after its timestamp, with the state as it is at that tick. The lag is reported as
  `max_measurement_latency_s` and nothing corrects for it.
- A gap in the IMU stream is bridged by holding the previous sample's accelerometer and
  gyro readings over the whole gap.
- GNSS runs at 5 Hz and vision at 20 Hz in the benchmark. Both are generated from the
  reference trajectory plus noise; neither is a sensor model of a real device.
- At the first IMU sample inside a GNSS outage the filter snapshots the visual anchor
  (used by the frozen-anchor cross-check, [ADR-0008](adr/0008-frozen-anchor-cross-check.md),
  which is implemented but never runs).

## State vector

The filter carries a 21-element error state. The nominal state is `(R, p, v, b_a, b_g)`.

| Index | Symbol | Meaning | Unit |
|---|---|---|---|
| 0:3 | `dtheta` | attitude error | rad |
| 3:6 | `dp` | position error | m |
| 6:9 | `dv` | velocity error | m/s |
| 9:12 | `db_g` | gyro bias error | rad/s |
| 12:15 | `db_a` | accelerometer bias error | m/s^2 |
| 15:18 | `c_p` | error of the stored visual anchor position | m |
| 18:21 | `c_t` | body-frame perturbation of the relative visual rotation (anchor model) | rad |

The anchor states are nuisance parameters. Their corrections are computed and
deliberately not applied (CN-003, see the comment in `_inject_correction`), which is
part of why visual aiding stays overconfident ([ADR-0001](adr/0001-anchor-as-filter-state.md),
[ADR-0003](adr/0003-ship-visual-disabled.md)).

**What `c_t` means.** The single-anchor model does not carry the stored anchor
attitude as a state. It carries `c_t` as a body-frame perturbation of the
relative rotation between the keyframe and the current pose: the measurement
model is `R_rel_meas = R_rel_pred Exp(-c_t)`, equivalently
`Exp(-c_t) = R_rel_pred^T R_rel_meas`. The anchor rotation Jacobian is exact
under this convention. Central differences of the filter's own residual pin it
in `tests/test_estimators.py`; the audit measured agreement of about `1e-10`
(CN-05). Reading `c_t` as the stored anchor-attitude error gives a different
Jacobian and a mismatch of up to 0.18 rad in the rotation block.

The anchor translation block has no `c_t` column, so it omits the `[t]x c_t`
term that the clone model carries. That omission is a known limitation of the
anchor model, which stays the declared-broken control ([ADR-0036](adr/0036-b1-is-closed-as-characterised-not-solved.md));
it is not changed here. The clone model, which does carry the stored pose as a
state, uses the stored-attitude convention and has both `c_t` columns.

## Seeding and determinism

- Every stochastic stream has its own seed field: `gnss.seed`, `vision.seed`,
  `camera_drop.seed`. The IMU noise seed is derived from the scenario name, the string
  `imu` and the GNSS and vision seeds, so overriding the seeds also changes the IMU
  noise realisation.
- The seed fields are separate but the sweeps and the base cases give them the same
  integer. GNSS noise and visual rotation noise then start from the same generator and
  are the same normal sequence (the visual translation noise has its own stream,
  [ADR-0033](adr/0033-one-convention-for-the-synthetic-visual-translation-noise.md)). The filter assumes independent sensor
  noise. On the development seeds the aggregate effect is within seed noise; see
  [the shared noise stream](calibration.md#the-shared-noise-stream-measurement-only).
- `navkit sweep seeds` overrides all three streams with the same integer. `navkit sweep
  scenes` varies the trajectory parameters instead (`seeded_scene`, ranges in
  `synthetic._SCENE_RANGES`) and leaves the noise seeds alone. The two axes are
  independent.
- The motion is built from `1 - cos(w t)` terms, so position, velocity and angular rate
  are exactly zero at `t = 0`. A filter initialised at the identity pose is exactly
  right at the first sample, which is what makes the fixture a known-answer test. The benchmark no longer starts
  the filter there: it starts at the truth plus an error drawn from the filter's declared prior (`initial_start`
  below, [ADR-0027](adr/0027-how-the-synthetic-runs-are-initialised.md)).
- The same code on the same machine gives byte-identical output once timing fields are
  stripped, and CI enforces that for the benchmark and the sweeps. Across platforms the
  benchmark is compared with the golden snapshot at a relative tolerance of 1e-9 plus an
  absolute floor of 1e-9, on Linux (Python 3.11, 3.12, 3.13), macOS and Windows (3.13). The
  first macOS and Windows runs differed by about 1e-7 because the synthetic IMU was a finite
  difference that amplified one-ulp differences in `cos`; it is now derived analytically
  ([ADR-0009](adr/0009-cross-platform-numerics.md)).

## Configuration reference

Defaults and types are the dataclass defaults. "Unit" is the unit the code uses, which
in a few places is not what the key's name suggests; those are called out in the table
and in [as implemented](#as-implemented-things-a-reader-should-know).

### Filter: `EskfConfig`

<!-- table:EskfConfig -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `imu_noise` | see ImuNoiseModel | `required` | Inertial noise model the filter assumes. |
| `gnss_position_sigma_m` | m | `0.8` | 1-sigma GNSS position noise declared to the filter. |
| `gnss_vertical_sigma_m` | m | `None` | 1-sigma for the vertical axis only. `None` uses `gnss_position_sigma_m` on all three axes. |
| `gnss_per_fix_covariance` | flag | `False` | Weight each fix with the variances in its own `GnssFix.cov` instead of the two sigmas above. Each fix carries three variances (a diagonal), so a correlation between axes cannot be expressed. A fix with no `cov` uses the sigmas. A variance that is negative, NaN or infinite raises `ValueError`: it is a defect in the data, so it is not counted as a gate rejection. |
| `gnss_per_fix_min_sigma_m` | m | `0.01` | Floor for the per-fix path only: each per-fix variance is raised to at least this sigma squared. A receiver that reports a variance of zero claims a perfect fix, and the filter would believe it. Must be finite and positive. No effect unless `gnss_per_fix_covariance` is on. |
| `gnss_enabled` | flag | `True` | Fuse GNSS fixes. |
| `vision_enabled` | flag | `False` | Fuse visual relative-pose updates. Off by default (ADR-0003, constraint S3). |
| `vision_rot_sigma_deg` | deg | `0.35` | 1-sigma of the measured relative rotation. |
| `vision_trans_sigma_m` | m | `0.05` | 1-sigma of the measured relative translation. |
| `vision_keyframe_interval` | accepted updates | `1` | Accepted visual updates between anchor re-commits; None holds one anchor for the run. |
| `vision_anchor_modelled` | flag | `True` | Carry the anchor error as filter state (true) or fold it into measurement noise (false, kept to reproduce the failure). |
| `anchor_pos_sigma_m` | m | `1.0` | Declared 1-sigma of a stored anchor position. |
| `anchor_rot_sigma_deg` | deg | `5.0` | Declared 1-sigma of the anchor attitude error `c_t`; the state-vector note above says what `c_t` means in each visual model. |
| `anchor_pos_drift_sigma_m_sqrt_s` | m per sqrt(s) | `0.0` | Random-walk strength on the anchor position. It enters Q as sigma^2 dt, so the variance grows by its square each second and the unit is m/sqrt(s). Called `anchor_pos_drift_sigma_m_s` until P5-05; the old name is accepted with a deprecation warning. |
| `anchor_rot_drift_sigma_deg_sqrt_s` | deg per sqrt(s) | `0.0` | Random-walk strength on the anchor attitude. Same convention as the position term. Old name `anchor_rot_drift_sigma_deg_s`, accepted with a warning. |
| `gate_sigma` | dimensionless | `5.0` | Reject the update when the squared Mahalanobis distance exceeds `gate_sigma^2` times the measurement dimension. Zero disables this gate. |
| `fdir_config` | see FdirConfig | `factory` | Chi-square fault detection, isolation and recovery policy. |
| `gravity` | m/s^2, world frame | `None` | Gravity vector; None uses (0, 0, 9.80665). |
| `initial_pos_sigma_m` | m | `1.0` | 1-sigma of the initial position error. |
| `initial_vel_sigma_m_s` | m/s | `0.5` | 1-sigma of the initial velocity error. |
| `initial_rot_sigma_deg` | deg | `2.0` | 1-sigma of the initial attitude error. |
| `initial_bias_sigma` | rad/s and m/s^2 | `0.0` | One value used for both the gyro-bias and accel-bias states, so its unit differs between them. Used for a bias whose own key below is unset. |
| `initial_gyro_bias_sigma` | rad/s | `None` | Initial 1-sigma of the gyro bias alone. `None` uses `initial_bias_sigma`. |
| `initial_accel_bias_sigma` | m/s^2 | `None` | Initial 1-sigma of the accelerometer bias alone. `None` uses `initial_bias_sigma`. |
| `process_noise_form` | none | `'textbook'` | How IMU white noise enters the process covariance. `legacy` puts `sigma_a^2 dt^3/3` on position and `sigma_g^2 dt^3/3` on attitude and has no velocity term. `textbook` uses `sigma_g^2 dt` on attitude and `sigma_a^2 dt` on velocity with the matching position terms. `textbook` is the default since [ADR-0014](adr/0014-textbook-imu-process-noise-by-default.md); `legacy` reproduces the earlier numbers. |
| `vision_model` | none | `'anchor'` | How the previous visual pose is carried. `anchor` stores a raw copy with a declared uncertainty and no correlation with the live state ([ADR-0001](adr/0001-anchor-as-filter-state.md)). `clone` carries it as a stochastic clone: six error states that start perfectly correlated with the live pose and enter the relative-pose measurement through their own Jacobians ([ADR-0017](adr/0017-stochastic-clone-for-the-visual-update.md)). Opt-in; the default is unchanged. |
| `vision_adaptive_scale` | none | `False` | An adaptive scale on the clone's visual measurement covariance, one scalar for the rotation block and one for the translation block ([ADR-0031](adr/0031-an-adaptive-visual-noise-scale.md)). Applies only to `vision_model='clone'`, and the benchmark refuses it together with a noise preset. Off, every output is unchanged. |
| `vision_scale_tau_s` | s | `5.0` | Forgetting time of the scale. A placeholder inside the grid of ADR-0031, to be fixed by the tuning package. Must be finite and positive. |
| `vision_scale_min` | none | `0.5` | Lower bound of the scale. A placeholder, as above. Must satisfy 0 < min <= 1. |
| `vision_scale_max` | none | `8.0` | Upper bound of the scale. A placeholder, as above. Must be at least 1. |
| `vision_gm_error` | none | `False` | A Gauss-Markov model of the temporally correlated part of the visual measurement error, as two more vector states in the stochastic clone ([ADR-0034](adr/0034-a-gauss-markov-model-of-the-correlated-visual-error.md)). Applies only to `vision_model='clone'`. It is refused together with `vision_adaptive_scale`, and the benchmark refuses it together with a noise preset. Off, every output is unchanged. |
| `vision_gm_tau_s` | s | `1.0` | Correlation time of the two Gauss-Markov states. A placeholder inside the grid of ADR-0034, to be fixed by the tuning package. Must be finite and positive. |
| `vision_gm_rho` | none | `0.5` | Share of the declared visual error variance that is correlated. A placeholder, as above. Must be strictly between 0 and 1. |
| `gnss_gm_error` | none | `False` | Adds three Gauss-Markov states for a time-correlated GNSS position error ([ADR-0041](adr/0041-a-correlated-error-term-for-the-gnss-update.md)). Off by default. Refused together with `vision_gm_error`. |
| `gnss_gm_tau_s` | s | `30.0` | Correlation time of the GNSS error states. A placeholder until a run declares it. Must be finite and positive. |
| `gnss_gm_sigma_m` | m | `1.5` | Stationary standard deviation per axis, added to the receiver sigma. A placeholder, as above. Must be finite and positive. |

**The Gauss-Markov model of the correlated visual error.** With `vision_gm_error` on, the stochastic clone carries two
more states, one for the error of the rotation measurement and one for the error of the translation measurement
([ADR-0034](adr/0034-a-gauss-markov-model-of-the-correlated-visual-error.md)). Each is a first-order Gauss-Markov process:
it decays towards zero with the correlation time `vision_gm_tau_s`, and noise is added so that its spread stays at a
fixed stationary value, the square root of `vision_gm_rho` times the declared sigma of that block. The measurement
equations gain the matching term, and the white part of each block keeps the rest of the declared variance, so the total
declared variance of the block does not change. The states are not reset when the clone is re-committed. This is a model
of a correlation that is declared in advance: it is not an estimate of the correlation from the data, and the filter is
not told which scenario it faces. It is opt-in and off by default, and with it off every output is byte-identical to the
output without it. It applies only to the clone, and the run statistics then also report the root mean square of each
estimated state over the run and the final standard deviation of each covariance block.

**The adaptive visual noise scale.** With `vision_adaptive_scale` on, the stochastic clone multiplies the covariance of
its visual measurement by one scalar for the rotation block and one for the translation block
([ADR-0031](adr/0031-an-adaptive-visual-noise-scale.md)). Each scalar is a moving average of how large the block's
innovations are against the declared noise. It is bounded, and every visual update contributes to it, whether the gate
accepted the update or not, with each contribution capped at the upper bound
([ADR-0032](adr/0032-the-adaptive-visual-scale-takes-every-visual-update.md)); the run statistics count the rejected
updates that entered. It is a catch-all for model error in the visual channel, which includes visual errors correlated over time and
any mismatch between the noise the filter assumes and the noise in the data. It is not an estimate of the sensor's noise. It is off by default, applies only to the
clone, and the run statistics report its mean, minimum, maximum and final values. A larger scale also lets larger
innovations through the gate, which can hide a visual fault, so its effect on fault detection is measured before any
candidate is evaluated.

### Fault detection: `FdirConfig`

<!-- table:FdirConfig -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `enabled` | flag | `True` | Run the chi-square FDIR layer. |
| `confidence_level` | probability | `0.999` | One minus the false-rejection probability on a healthy sensor. |
| `max_consecutive_rejections` | updates | `5` | Consecutive rejections before a channel is declared faulty. |
| `auto_recovery_count` | updates | `10` | Consecutive accepts needed to clear a declared fault. |
| `reacq_consecutive_rejections` | updates | `3` | Consecutive gate failures that make a channel eligible for adaptive inflation. |
| `reacq_window` | updates | `5` | Gate outcomes retained per channel (reporting only). |
| `max_inflation_factor` | ratio | `100.0` | Ceiling on variance an adaptation may add, as a multiple of the named variance. |
| `reacq_sigma_m` | m | `3.0` | 1-sigma of position uncertainty admitted to a re-acquiring channel. |
| `max_drift_sigma_mps` | m/s | `0.5` | 1-sigma per second by which a dead-reckoned position may be wrong. |
| `reaccept_margin` | fraction | `0.25` | How far inside the gate a re-accepted innovation must sit; valid range (0, 1]. |
| `spoof_grant_threshold` | grants | `2` | Inflation grants in one episode before the channel is treated as spoofed (ADR-0007). |
| `spoof_lockout_s` | s | `60.0` | Time a channel stays locked out once treated as spoofed. |
| `spoof_reexpansion_factor` | granted sigma | `2.0` | Extra covariance forced onto the block when a channel is locked out. |

### Inertial noise: `ImuNoiseModel`

Used twice: by the filter (inside `EskfConfig.imu_noise`) to size its process noise, and
by the scenario to corrupt the synthetic IMU.

The dataclass defaults below are all zero, meaning noise off. A `Scenario` does not use
them: it starts from `navkit.io.imu.DEFAULT_NOISE`, an order-of-magnitude set for an
industrial MEMS unit (gyro noise 2e-4, accelerometer noise 2e-3, gyro bias walk 2e-6,
accelerometer bias walk 1e-4, in the units below).

<!-- table:ImuNoiseModel -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `gyro_noise_density` | rad/s/sqrt(Hz) | `0.0` | Gyro white noise. |
| `accel_noise_density` | m/s^2/sqrt(Hz) | `0.0` | Accelerometer white noise. |
| `gyro_bias_rw` | rad/s per sqrt(s) | `0.0` | Gyro bias random walk. Q adds rw^2 dt per step. |
| `accel_bias_rw` | m/s^2 per sqrt(s) | `0.0` | Accelerometer bias random walk. Q adds rw^2 dt per step. |
| `gyro_bias_sigma` | rad/s | `0.0` | 1-sigma of the initial gyro bias the generator draws, per axis, on its own random stream. The benchmark filter is told the same value as its initial gyro-bias uncertainty. |
| `accel_bias_sigma` | m/s^2 | `0.0` | The same for the accelerometer bias. |

### Synthetic motion: `SyntheticConfig`

Every amplitude is a peak-to-trough excursion of a `1 - cos` term.

<!-- table:SyntheticConfig -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `duration_s` | s | `30.0` | Length of the generated motion. |
| `rate_hz` | Hz | `100.0` | Sample rate of the reference trajectory. |
| `radius_m` | m | `4.0` | Peak-to-trough excursion of the dominant x oscillation (y uses 0.6 of it at 1.5x the frequency). |
| `circles` | cycles | `1.5` | Cycles of the dominant x oscillation over the run. |
| `sway_amplitude_m` | m | `0.6` | Peak-to-trough sway. |
| `sway_cycles` | cycles | `3.0` | Sway cycles over the run. |
| `yaw_amplitude_deg` | deg | `35.0` | Peak-to-trough yaw. |
| `yaw_cycles` | cycles | `1.0` | Yaw cycles over the run. |
| `roll_amplitude_deg` | deg | `4.0` | Peak-to-trough roll. |
| `roll_cycles` | cycles | `6.0` | Roll cycles over the run. |
| `height_amplitude_m` | m | `0.15` | Peak-to-trough height change. |
| `start_position` | m, world frame | `(1.0, 0.0, 1.6)` | Position at t = 0. |

### Scenario: `Scenario`

<!-- table:Scenario -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `name` | text | `required` | Case name. |
| `description` | text | `''` | Free text. |
| `gnss` | see GnssConfig | `factory` | GNSS model. |
| `vision` | see VisionConfig | `factory` | Vision model. |
| `imu_noise` | see ImuNoiseModel | `factory` | Noise the IMU stream is corrupted with. |
| `imu_noise_scale` | ratio | `1.0` | Multiplies every IMU noise term. |
| `imu_outages` | list of Outage | `factory` | Windows with no IMU samples. |
| `gnss_outages` | list of Outage | `factory` | Windows with no GNSS fixes. |
| `vision_outages` | list of Outage | `factory` | Windows with no visual updates. |
| `camera_drop` | see CameraDropConfig | `None` | Bursty frame loss; None means none. |
| `vision_time_offset_s` | s | `0.0` | Added to the visual timestamps. |
| `imu_time_offset_s` | s | `0.0` | Added to the IMU timestamps. |
| `gnss_time_offset_s` | s | `0.0` | Added to the GNSS timestamps. |
| `notes` | text | `''` | Free text. |

### GNSS: `GnssConfig`

<!-- table:GnssConfig -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `enabled` | flag | `True` | Produce GNSS fixes at all. |
| `rate_hz` | Hz | `5.0` | Fix rate. |
| `sigma_m` | m | `0.8` | 1-sigma white position noise per axis. |
| `multipath_sigma_m` | m | `0.0` | Stationary 1-sigma of a slow common-mode bias (Gauss-Markov). Zero disables it. A surrogate, not a multipath model. |
| `multipath_tau_s` | s | `30.0` | Correlation time of that bias. |
| `seed` | integer | `0` | Seed of the GNSS noise stream. |

### Vision: `VisionConfig`

<!-- table:VisionConfig -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `enabled` | flag | `True` | Produce visual relative-pose updates at all. |
| `rate_hz` | Hz | `20.0` | Update rate. |
| `rot_sigma_deg` | deg | `0.35` | 1-sigma noise on the relative rotation. |
| `trans_sigma_m` | m | `0.05` | 1-sigma noise on the relative translation. |
| `noise_multiplier` | ratio | `1.0` | Scale applied to both visual noise terms. |
| `rereference` | bool | `False` | After frames are dropped, make each delivered measurement relative to the last delivered frame, with a fresh draw of the same per-measurement noise. Off by default, because the generator otherwise measures against a dropped frame, which a filter comparing with its last received frame cannot be consistent with. |
| `noise_corr_s` | s | `0.0` | Correlation time of the per-measurement errors. `0` draws them independently. Above `0` they are filtered across frames with the marginal spread unchanged, as errors are when consecutive frames share features. A stress option. |
| `outlier_fraction` | ratio | `0.0` | Share of frames whose error is multiplied by `outlier_scale`, as with a wrong feature match. A stress option. |
| `outlier_scale` | ratio | `20.0` | Factor on the error of an outlier frame. |
| `scale_sigma` | ratio | `0.0` | Fractional error on the translation scale, a slowly drifting Gauss-Markov process, as monocular scale drifts. A stress option. |
| `scale_tau_s` | s | `30.0` | Correlation time of that scale error. |
| `seed` | integer | `0` | Seed of the vision noise stream. |

### Camera drops: `CameraDropConfig`

<!-- table:CameraDropConfig -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `drop_fraction` | fraction | `0.2` | Fraction of frames dropped. |
| `burst_period_s` | s | `2.0` | Period of the drop bursts. |
| `seed` | integer | `0` | Seed of the drop pattern. |

### Outage window: `Outage`

<!-- table:Outage -->
| Key | Unit | Default | Meaning |
|---|---|---|---|
| `start_s` | s | `required` | Start of the window. |
| `duration_s` | s | `required` | Length of the window; it is half-open, [start, start + duration). |

### What `configs/benchmark.yaml` can set

`defaults.synthetic` and `cases.<name>.synthetic` merge into `SyntheticConfig`.
`cases.<name>.scenario` is parsed into `Scenario` (unknown keys are rejected).
`defaults.estimator` and `cases.<name>.estimator` accept only these keys; everything
else in `EskfConfig` (the gate, FDIR policy, initial uncertainty, gravity) keeps its
default in the benchmark:

| Key | Effect |
|---|---|
| `class` | `ErrorStateKalmanFilter` (default) or `DeadReckoning` |
| `vision_fuse` | fuse visual updates; the scenario's `vision.enabled` alone is not enough |
| `vision_keyframe_interval`, `vision_anchor_modelled` | as in `EskfConfig` |
| `anchor_pos_sigma_m`, `anchor_rot_sigma_deg` | as in `EskfConfig` |
| `anchor_pos_drift_sigma_m_sqrt_s`, `anchor_rot_drift_sigma_deg_sqrt_s` | as in `EskfConfig`; the old `_m_s` and `_deg_s` names are accepted with a deprecation warning |
| `rpe_delta_s` | spacing of the relative-pose-error metric, s |
| `initial_start` | where an ESKF case starts: `origin` (the identity pose at the origin), `truth`, or `prior_draw` (the true initial state plus a draw from the filter's declared position, velocity and attitude priors, from a stream seeded by the case seed; biases start at zero). The benchmark file sets `prior_draw`. The dead-reckoning control always starts at the truth ([ADR-0027](adr/0027-how-the-synthetic-runs-are-initialised.md)) |
| `gnss_sigma_scale`, `vision_sigma_scale` | multiply the GNSS or vision noise the *filter* assumes (default 1); the generator keeps the true noise |
| `vision_noise_preset` | a named value for `vision_sigma_scale`, only with `vision_model: clone` and not together with it. `measured-front-end` is four times the measured visual noise ([ADR-0024](adr/0024-assumed-noise-for-the-opt-in-clone.md), [real front end](real_front_end.md)) |
| `vision_adaptive_scale`, `vision_scale_tau_s`, `vision_scale_min`, `vision_scale_max` | as in `EskfConfig`; the scale is refused together with `vision_noise_preset` and with `vision_model: anchor` |
| `vision_gm_error`, `vision_gm_tau_s`, `vision_gm_rho` | as in `EskfConfig`; the model is refused together with `vision_noise_preset`, with `vision_adaptive_scale` and with `vision_model: anchor` |

By default the filter's GNSS and vision noise are taken from the scenario's sensor model, so
the filter is told the true noise level. One benchmark case inflates the visual noise (the correlated-error case of the
clone), and `navkit sweep mismatch` varies both ([Noise mismatch](mismatch.md)).

## Result JSON contract

`navkit run` writes one JSON document (`schema: navkit-benchmark/1`).

<!-- keys:top -->
| Key | Meaning |
|---|---|
| `schema` | Format name and version. |
| `claim_type` | Always `MEASUREMENT` here; see `navkit.analysis.findings`. |
| `data_class` | Always `synthetic`. |
| `disclaimer` | Standing statement that these are not field measurements. |
| `environment` | Python, NumPy and platform of the run. Not part of any comparison. |
| `config_file` | Label of the scenario file used. |
| `config_sha256` | Hash of the scenario file bytes. |
| `cases` | List of per-case records, below. |

Each case record:

<!-- keys:case -->
| Key | Meaning |
|---|---|
| `name`, `description` | Case name and text. |
| `claim_type`, `data_class` | As above. |
| `config_hash` | Hash of the scenario and the estimator configuration. |
| `seed`, `scene_seed` | Noise seed and trajectory seed (`null` when not overridden). |
| `synthetic` | The `SyntheticConfig` used. |
| `scenario` | The `Scenario` used, as a dictionary. |
| `estimator` | The estimator class and its full configuration. |
| `manifest` | What the injection layer applied, measured rather than declared. |
| `outages` | Per-outage error at the start, peak, end and growth. Present when the estimator reports a covariance and the scenario has GNSS outages. |
| `outage_calibration` | Mean NEES and 2-sigma coverage over the epochs inside the configured GNSS outage windows, half-open `[start, start + duration)`, with the windows and the epoch count. The `headline` values stay over the whole run. Present under the same conditions as `outages`. |
| `runtime_s` | Wall-clock time of the estimator. Excluded from every comparison. |
| `stats`, `summary` | Counters: fixes used and rejected, FDIR state, final and maximum position sigma, latency. |
| `ate` | Absolute trajectory error under four alignments (`none`, `rigid`, `rigid_start`, `similarity`). |
| `headline` | The numbers the README quotes: ATE (`alignment: none`), rotation error, mean NEES, expected NEES, coverage at 1, 2 and 3 sigma, claimed sigma, verdicts, `consistent`, and the effective sample size `n_eff` behind the verdicts with `n_eff_truncated` ([ADR-0029](adr/0029-how-a-single-runs-verdict-is-formed.md)). Covariance fields are absent for dead reckoning. |
| `calibration` | Full calibration report: coverage points with intervals, conformal radius, inflation to reach 95%, verdicts. Absent for dead reckoning. |
| `drift` | Drift as a percentage of path length and of time, with a fitted growth rate. |
| `rpe_1s` | Relative pose error over 1 s windows, translation and rotation. |
| `error_time_series` | Position error and the filter's claimed per-axis sigma against time (`t`, `position_error_m`, `claimed_sigma_p_m`). Present when the estimator reports a covariance. |

The golden snapshot (`tests/golden/benchmark.json`) is the executable form of this
contract for the seeded benchmark.

## Integrity status record

The ESKF runner puts one `IntegrityStatus` per epoch in `trajectory.metadata["integrity"]` (schema version 1,
[ADR-0035](adr/0035-the-integrity-status-record.md)). `navkit.integrity.write_csv` writes the same records, one row per
epoch in time order, with the schema version on every row. It is for downstream decision logic that must not read
filter internals. It says whether the claimed uncertainty may be believed. It says nothing about accuracy.

| Field | Meaning |
|---|---|
| `t`, `position` | Epoch time in seconds and the estimated position. |
| `sigma_h`, `sigma_v` | Claimed standard deviation: horizontal is the square root of the mean of the two horizontal variances. |
| `nis_state` | `ok`, `diverging` or `unknown`, derived from the NIS window monitor of ADR-0006 with no new threshold. `diverging` when any channel has its last three outcomes rejected. `unknown` when no channel has history. |
| `monitored` | True when at least one channel has history in its NIS window at this epoch. |
| `seconds_since_absolute_fix` | Time since the last accepted GNSS fix, or since the start when there has been none. |
| `aiding` | The enabled aiding sources, from `gnss` and `vision`. |
| `usable`, `reason` | The usable rule, below, and the code of the first condition that failed or `ok`. |

`usable` is true only when all of these hold, tested in this order: `sigma_h` and `sigma_v` are finite
(`sigma_not_finite`); `nis_state` is not `diverging`, where `unknown` counts as not contradicted (`nis_diverging`);
every enabled aiding source other than `gnss` has passed a calibration gate (`aiding_not_calibrated`). No vision
configuration has passed the gate of ADR-0028 or ADR-0030, and B1 is closed as characterised (ADR-0036), so with
vision on the record is never usable.

The NIS state is not evidence of calibration. A filter that is confidently wrong can report `ok`; the single-anchor
case is the control for that. Where GNSS is denied and vision is off, `monitored` is false and `nis_state` is
`unknown` once the windows hold nothing, which tells a consumer that nothing could be checked. The NIS windows do not
age (issue #181), so `monitored` can stay true on old history after GNSS is lost. Read `seconds_since_absolute_fix`
with it. A change of fields, of their meaning or of the rule is a new schema version and a new ADR.

## As implemented: things a reader should know

These are observations of the code as it stands, recorded so that nobody has to
rediscover them. Items 1 to 4 were changed since; the others are still as described.

1. **`gyro_bias_sigma` and `accel_bias_sigma` are now read.** The generator draws an initial bias
   from each, per axis, on a separate random stream, so the white noise and the random walk of every
   scenario are drawn as before. The benchmark filter is told the same sigmas as its initial bias
   uncertainty. Before this, both were accepted, scaled and hashed but read by nothing.
2. **Two drift keys were named per second and are per square-root second.**
   They enter the process noise as `sigma^2 dt`, so a value of 0.01 means a variance that
   grows by 1e-4 per second, and the unit is m/sqrt(s) and deg/sqrt(s). They are now
   `anchor_pos_drift_sigma_m_sqrt_s` and `anchor_rot_drift_sigma_deg_sqrt_s`. The old names are
   accepted by the constructor and as estimator keys, with a deprecation warning; the value is
   unchanged. Reading an old name from a config object returns `None`.
3. **`initial_bias_sigma` is one number for two units.** It sets the initial standard
   deviation of the gyro bias (rad/s) and of the accelerometer bias (m/s^2). The two keys
   `initial_gyro_bias_sigma` and `initial_accel_bias_sigma` now set them separately, and either
   falls back to `initial_bias_sigma` when unset.
4. **Process noise on velocity was missing, and the default now has it.** The `legacy` form of
   `_process_noise` added the rate-noise terms to the attitude and position blocks only, in a `dt^3/3`
   form, and none to velocity. The default `textbook` form adds `sigma_a^2 dt` to velocity with the
   matching position terms, and `sigma_g^2 dt` to attitude ([ADR-0014](adr/0014-textbook-imu-process-noise-by-default.md)).
   The bias random walks are `sigma^2 dt` in both. The benchmark results move little between the two
   forms because the synthetic IMU noise is small and the aiding is frequent.
5. **The filter is told the true sensor noise** unless the scale keys are set. The
   scenario's GNSS and vision sigmas feed both the generator and the filter. Mismatched
   noise is not exercised by any benchmark case; `navkit sweep mismatch` measures it
   ([Noise mismatch](mismatch.md)).
6. **The reference frame is the filter's frame.** The fixture and the filter share a frame. The filter starts at
   the truth plus an error drawn from its declared prior (`initial_start: prior_draw`,
   [ADR-0027](adr/0027-how-the-synthetic-runs-are-initialised.md)), so ATE with `alignment: none` is the headline,
   there is no alignment error to absorb, and the start error is part of what it scores.

## FMEA-lite

One row per fault mode the simulator can inject, with what the filter does about it
and where the evidence is. "Benchmarked" means a case in `configs/benchmark.yaml`
exercises it; "unit-tested" means only the code path is tested, not the effect on
accuracy or calibration. This is a map of what is known, not a safety analysis.

| Fault mode | Injected by | Detection and mitigation | Evidence | Status and residual gap |
|---|---|---|---|---|
| GNSS denial | `gnss_outages` | The filter dead-reckons; covariance grows. Re-acquisition after the outage can use bounded adaptive inflation ([ADR-0006](adr/0006-nis-window-monitor.md)). | Benchmark `outage_control` (README table); `navkit sweep outages`; `tests/test_nis_monitor.py` | Benchmarked, and swept over 8 outage windows: stays calibrated (coverage 97.3% to 100.0% in all 40 runs). |
| GNSS denial with visual aiding | `gnss_outages` with `vision_fuse` | Visual relative pose with an anchor modelled as state ([ADR-0001](adr/0001-anchor-as-filter-state.md)). | Benchmark `outage_visual`; `navkit sweep outages` | Benchmarked and swept. Overconfident in all 40 sweep runs, including 5 s outages (measured once on one machine, not checked by CI, at 946d661). Not more accurate than the control in any of the 8 windows with the start drawn from the declared prior. Structural, not a fault: shipped disabled ([ADR-0003](adr/0003-ship-visual-disabled.md)). |
| Camera frame loss | `camera_drop`, `vision_outages` | Missed frames are simply absent; the relative pose then spans a longer baseline. | Benchmark `outage_visual_degraded_camera`; `test_camera_drop_*` in `tests/test_thresholds_and_injection.py`; `navkit sweep faults` | Benchmarked for one bursty pattern (30% of frames, 1 s bursts). Vision outages of 2 s and 5 s are measured in the [fault matrix](faults.md): error rises slowly and nothing is detected, because a missing measurement is not an outlier. |
| IMU sample loss | `imu_outages` | The previous reading is held over the gap. An outage that removes almost every sample is refused. | `test_imu_outage_*` in `tests/test_thresholds_and_injection.py`; `navkit sweep faults` | Measured ([fault matrix](faults.md)). A 2 s loss raises position error by two orders of magnitude and the FDIR layer declares the healthy GNSS channel faulty; a 0.5 s loss is not declared but costs calibration. |
| Timestamp offset (IMU, GNSS, vision) | `*_time_offset_s` | None: no latency compensation. | `test_inject_applies_a_vision_time_offset` (injection only); `navkit sweep faults` | GNSS and vision measured ([fault matrix](faults.md)). A GNSS offset degrades calibration with no detection; a vision offset shows nothing on an already uncalibrated case. IMU offset not measured. Every scenario goes through the injection layer, so a time offset on its own takes effect ([ADR-0012](adr/0012-every-scenario-is-injected.md)). |
| IMU noise and bias | `imu_noise`, `imu_noise_scale` | Filter carries gyro and accelerometer bias states and a matching process noise. | Every benchmark case uses the default noise at scale 1, since every scenario is injected ([ADR-0012](adr/0012-every-scenario-is-injected.md)); `test_every_benchmark_case_goes_through_the_injection_layer` | Only scale 1 is run. The bias sigma fields set the generator's initial bias and the benchmark filter's initial bias uncertainty ([ADR-0015](adr/0015-initial-imu-bias-sigmas-are-read.md)). A noiseless IMU is `imu_noise_scale: 0`. |
| Sensor noise mismatch (assumed GNSS or vision noise differs from the true noise) | `estimator.gnss_sigma_scale`, `estimator.vision_sigma_scale` | None specific. The chi-square gate and the NIS monitor work from the assumed noise. | `navkit sweep mismatch`; [Noise mismatch](mismatch.md) | Swept over nine factors for `gnss_only` and `outage_control`. An optimistic model makes the gate reject healthy fixes and calibration is lost between 0.7 and 0.8 of the true noise; a pessimistic one is loose, not wrong. A vision-noise mismatch is not swept. |
| GNSS multipath, single spike | measurement outlier | Chi-square gate rejects it once, with a stated false-alarm rate ([ADR-0005](adr/0005-chi-square-fdir-gating.md)); recovers on the next good fix. | `test_a_single_multipath_spike_is_rejected_once_and_recovers_immediately` in `tests/test_fdir.py`; `navkit sweep faults` | Measured ([fault matrix](faults.md)): the gate rejects a 20 m spike in every seed, no fault is declared and the error does not move. |
| GNSS slow bias | `gnss.multipath_sigma_m`, `multipath_tau_s` | None specific. A Gauss-Markov surrogate, not a multipath model. | The model is in `sensors/models.py`; `navkit sweep faults` | Measured ([fault matrix](faults.md)): mostly invisible to the gate at 1 sigma, and the filter becomes overconfident. |
| GNSS spoofing, large sustained offset | measurement offset (unit tests inject it directly) | Gate rejects; after `max_consecutive_rejections` the channel is isolated as faulty ([ADR-0005](adr/0005-chi-square-fdir-gating.md)). Inflation is capped and not available to visual channels. | `test_a_persistent_spoofed_signal_isolates_the_channel` (`tests/test_fdir.py`); `test_a_large_sustained_offset_is_not_followed`, `test_inflation_is_not_available_to_the_visual_channels` (`tests/test_nis_monitor.py`); `navkit sweep faults` | Measured ([fault matrix](faults.md)): declared in every seed at 10 m and 40 m, 0.8 s after onset. Declaring is not protecting: the 10 m case costs far more error than the 40 m one. A 3 m offset is rejected but mostly not declared in time. The benchmark itself has no spoofing case. |
| GNSS spoofing, modest offset after an outage | measurement offset after denial | Escalation to a 60 s lockout exists ([ADR-0007](adr/0007-spoof-permanence-hysteresis.md)) but its trigger does not fire on the measured case; the frozen-anchor cross-check is implemented and unreachable ([ADR-0008](adr/0008-frozen-anchor-cross-check.md)). | `TestPermanenceIsStillUndetected` is `xfail` on purpose (`tests/test_nis_monitor.py`); `navkit sweep faults` | **Open.** Measured ([fault matrix](faults.md)): at 3 m and 10 m the declarations match the control's false alarms, so the spoof is not detected; at 22 m it is declared in every seed and the error is still above the control's. |
| Covariance corruption (loss of symmetry or positive semi-definiteness) | numerical | Joseph-form update ([ADR-0002](adr/0002-joseph-covariance-form.md)); NEES scorer floors small eigenvalues. | `tests/test_estimators.py`, `tests/test_calibration.py` | Property tests (`tests/test_properties.py`) check symmetry, positive semi-definiteness and orthonormality after every update on random inputs; they cannot distinguish the Joseph form from the textbook update. |
