"""Error-state Kalman filter fusing inertial, GNSS and visual data.

Formulation
-----------
Nominal state ``x = (R, p, v, b_a, b_g)``. The filter carries a 21-dimensional
*error* state in the order

    ``[dtheta (0:3), dp (3:6), dv (6:9), db_g (9:12), db_a (12:15),
       c_p (15:18), c_t (18:21)]``

The first fifteen are the usual inertial states. ``c_p`` names the stored
anchor position error. ``c_t`` names a body-frame perturbation of the relative
visual rotation in the single-anchor model, and the stored-pose attitude error
in the clone model; ``_vision_update`` gives the convention for each. Both are
nuisance parameters, not physical states, needed because an anchor is a pose the
filter itself produced and its error is therefore not independent evidence. The
module docstring below explains the failure they fix and the one they do not.

The convention that the true state relates to the nominal one as
``R_true = R Exp(dtheta)``, ``p_true = p + dp``, ``v_true = v + dv``, and the
biases additively. Gravity is a known constant, not a filter state.

This is the textbook first-order error-state formulation, not an invariant
one: the update equations are linearised around the current estimate and the
transport is not enforced through the group. That choice is deliberate and
documented in ``docs/architecture.md`` -- an invariant EKF gives marginally
better behaviour in fast rotation, and buys it with algebra that a reader
cannot check by inspection.

Process model (discrete, first order), with ``a = accel - b_a``:

    dp'    = dp + dv dt
    dv'    = dv - R [a]x dt dtheta - R dt db_a
    dtheta' = Exp(-omega dt) dtheta - dt db_g

Measurement models
------------------
* **GNSS position**: ``z = p``, ``H = [0 I 0 0 0]``.
* **Visual relative rotation** ``R_rel = R_{i-1}^T R_i``: the residual is
  ``Log(R_rel_meas R_rel_pred^T) = Log(R_rel_pred Exp(dtheta) R_rel_pred^T) =
  R_rel_pred dtheta``, so the attitude block of ``H`` is ``R_rel_pred`` and not
  the identity. The two agree only when ``R_rel_pred`` is the identity. With the
  anchor modelled, ``c_t`` enters through ``-R_rel_pred J_r(c_t)``. It is a
  perturbation of the relative rotation, not the stored anchor attitude (see
  ``_vision_update``); that Jacobian is exact under the stated generative model.
  The noise covariance is isotropic.
* **Visual relative translation** ``t_rel = R_{i-1}^T (p_i - p_{i-1})``: with
  ``h(x) = R_prev^T (p_cur - p_prev)`` the residual is
  ``t_meas - h(x_nom)`` and ``H = [0 R_prev^T 0 0 0]``. With the anchor modelled
  the ``c_p`` column is ``-R_prev^T`` and there is no ``c_t`` column; the omitted
  ``[t]x c_t`` term is a known limitation of the anchor model.

The previous side of a visual constraint is the filter state saved at the
*previous visual update*, not at the previous inertial tick. At 200 Hz
inertial against 20 Hz vision those are different poses, and using the inertial
tick would make the relative constraint compare the current frame with itself.

After fault detection, a positive ``gate_sigma`` gates the whole update.
The filter rejects it when the squared Mahalanobis distance of the innovation
exceeds ``gate_sigma**2`` times the number of measurement components.
The run reports how many updates were rejected.

Fusing vision without corrupting the filter
-------------------------------------------
A relative-pose visual measurement constrains how the vehicle *moved*, not where
it *is*. Fusing one by re-deriving the visual anchor from the filter's own
corrected state -- the obvious implementation, and the one this filter started
with -- turns the two into the same thing: the filter is handed its own output
and averages it as though it were fresh independent evidence. The covariance
collapses, and once it has collapsed the filter is certain and wrong.

Measured figures for the failing configuration, the FDIR-gated one and the
anchor-as-a-state fix are in ``docs/results.md``, generated from the benchmark.
They are not quoted here, because a typed copy goes stale.

The failure in one line: the claimed 1-sigma is centimetres while the error is
metres, and the innovation gate discards a large share of the absolute GNSS
fixes as outliers. A system monitoring only its own gating counters would see
this as "vision is noisy", when the actual fault is that vision has silenced the
GNSS.

With the FDIR gate active (ADR-0005) the error drops, which looks like an
improvement. It is not one. More of the absolute fixes are discarded, and the
claimed 1-sigma is unchanged, so the NEES stays far from calibrated. The gate is
applying a chi-square test to an innovation covariance that the defect has
already made wrong, and a stricter threshold on a wrong denominator buys a
smaller number rather than a more correct filter. The run that the regression
test measures is the FDIR-off one, on purpose: FDIR partially masks this defect,
and a test that measured the masked version would be measuring the mitigation
rather than the fault.

The fix is to carry the anchor error as states in the covariance, and it takes three things that are easy to get wrong:

* The anchor error is carried as six states (``c_p``, ``c_t``) in the covariance,
  rather than folded into the innovation covariance. An error common to every
  visual update is a quantity to be tracked, not noise to be divided down. The
  states carry a declared prior and their correlation with the live state. The
  correction computed for them is *not* applied to the stored anchor, so they do
  not estimate the anchor error (CN-003, ADR-0001; the reasoning is in the
  comment in ``_inject_correction``).
* Those states are given a *declared* uncertainty, not the filter's own
  covariance. Deriving the new anchor's uncertainty from the current covariance
  is circular, and it ratchets the overconfidence downward at every re-commit.
* The covariance update uses the Joseph form. The textbook shortcut
  ``(I - K H) P`` is symmetric but not positive semidefinite; with the anchor
  states it drove the smallest eigenvalue negative within two visual updates,
  which is a physically meaningless covariance rather than a small inaccuracy.

With GNSS available and vision enabled, the visual channel no longer causes the
GNSS fixes to be rejected (pinned by
``test_enabling_the_visual_channel_no_longer_silences_the_gnss``). The benchmark
measures calibration in that configuration only with an outage (``outage_visual``).
Vision with no GNSS at all is not calibrated: the ``vision_only`` row is badly
overconfident, because nothing constrains the absolute position. The generated
figures are in ``docs/results.md`` and the README table.

The limit that remains
----------------------
Under a GNSS denial the same filter still over-trusts vision: the error is
metres against a claimed 1-sigma of centimetres, and the mean NEES is far above
its expected value (``outage_visual`` in ``docs/results.md`` and the README
table). The cause is structural rather than a matter of tuning. The information
a visual measurement carries about *absolute* position is the Schur complement

    P_pp - P_pc P_cc^-1 P_cp

Declaring the anchor blocks uncorrelated collapses this to ``P_pp``: the
measurement acts as if the anchor did not exist. Declaring them perfectly
correlated -- which is the honest description of an anchor copied from the
current estimate -- collapses it to zero and makes the measurement model exactly
degenerate, which is numerically unusable. The truth lies between those extremes
and cannot be represented by one anchor state, because a chain of relative
measurements is only jointly informative about position once the *whole* chain
is considered. That requires a pose graph over the visual keyframes, not a
single-anchor ESKF, and it is the change this project has not made.

So the visual channel ships disabled by default. The failure above is not a
reason to hide it, and it stays measured in ``docs/results.md``; it is a reason
not to hand a caller a filter that silently reports centimetres of uncertainty
while being metres wrong.
``vision_anchor_modelled`` is exposed only so the regression tests can reproduce
the middle row.

Known simplifications
---------------------
* Measurements are applied at the next inertial tick, so a measurement carries
  a latency of up to one IMU period (5 ms at 200 Hz). This is recorded in the
  result and is far below the timescales this project studies, but it does put
  a floor under the effect of the ``timestamp_offset`` scenario.
* With the visual channel disabled there is no constraint tying the bias states
  to anything but GNSS excitation, so a vision-only run has no absolute
  reference at all. Its error grows, and the covariance is expected to grow with
  it; a vision-only run cannot demonstrate a benefit over dead reckoning and must
  not be reported as one.
* The camera-to-IMU extrinsic is assumed identity.
* No motion-constrained zero-velocity or zero-rotation update is applied, so
  bias observability comes only from GNSS excitation over the sequence.
* ``run(t0=...)`` truncates the inertial stream and *cold-starts* the filter at
  that instant with zero position, zero velocity and identity attitude. It does
  not mean "assist until t0 and then deny". A denial window must be expressed as
  a scenario on the fix stream, not as a start time.
"""

from __future__ import annotations

import math
import time
import warnings
from dataclasses import InitVar, dataclass, field
from typing import NotRequired, TypedDict

import numpy as np

from ..fdir.fdir_manager import (
    FdirConfig,
    FdirManager,
    GatingDecision,
)
from ..geometry.rigid import rot_exp, rot_log, rot_right_jacobian
from ..geometry.rigid import skew as _skew
from ..integrity import IntegrityStatus, make_status
from ..io.imu import ImuNoiseModel
from ..types import GRAVITY, GnssFix, ImuSample, Trajectory, VisionUpdate
from .dead_reckoning import EstimatorResult
from .visual_scale import VisualScale

_IDX_THETA = slice(0, 3)
_IDX_P = slice(3, 6)
_IDX_V = slice(6, 9)
_IDX_BG = slice(9, 12)
_IDX_BA = slice(12, 15)
#: Error in the *stored* visual anchor position. This is a nuisance parameter, not
#: a physical state: the anchor pose is a constant, but its error is unknown and
#: common to every visual update, so it has to be estimated rather than assumed
#: away. It carries no process noise, which is precisely what stops the filter
#: from averaging it down like a random walk.
_IDX_CP = slice(15, 18)
#: The anchor rotation nuisance. In the single-anchor model this is a body-frame
#: perturbation of the relative rotation, not the stored attitude error; in the
#: clone model it is the stored pose's attitude error. See ``_vision_update``.
_IDX_CT = slice(18, 21)

#: Nominal states, then the two anchor nuisance blocks. The dimension is derived
#: from these slices rather than written as a literal, so a change cannot
#: silently disagree with the matrices built from it.
_N_NOMINAL = 15
_N_STATES = 21
#: The Gauss-Markov model of the correlated visual error (ADR-0034) appends six states after the clone blocks: the error
#: of the rotation measurement and the error of the translation measurement, each a vector in the frame of the
#: measurement. They exist only with ``EskfConfig.vision_gm_error`` on, and then the filter has ``_N_STATES + _N_GM``
#: of them. ``_N_STATES`` stays 21, the size without the model.
_IDX_ER = slice(_N_STATES, _N_STATES + 3)
_IDX_ET = slice(_N_STATES + 3, _N_STATES + 6)
_N_GM = 6
#: The optional Gauss-Markov model of a time-correlated GNSS error (issue #244) appends three states, the error of the
#: GNSS position fix, in the same place. It is refused together with the visual model, so the two never share the slot.
_IDX_EG = slice(_N_STATES, _N_STATES + 3)
_N_GG = 3


class _AnchorSnapshot(TypedDict):
    """The visual anchor as it stood when a GNSS outage began.

    Copied rather than referenced so that later updates cannot retroactively
    change what the outage-start state was, which is what makes the ADR-0008
    cross-check a statement about the past instead of about now.
    """

    R_vk: np.ndarray
    p_vk: np.ndarray
    c_p: np.ndarray
    c_t: np.ndarray
    P_p_vk: np.ndarray
    P_cp: np.ndarray


class FilterState(TypedDict):
    """The filter's propagated state.

    This was annotated ``dict[str, np.ndarray]``, which was wrong in both
    directions: it forbade the integers, the boolean, and the ``None`` that the
    state genuinely holds, so the 12 type errors it produced were being silenced
    with ``disable_error_code`` in ``pyproject.toml``. Naming the members makes
    a wrong key or a wrong dtype a type error at the point of the mistake, and
    it lets the silence be removed.

    ``anchor_snapshot`` is optional in practice -- it is absent until the first
    GNSS outage opens, and the cross-check falls back to the live anchor when it
    is missing -- so ``total=False`` models that honestly.
    """

    # 21-state error state: 15 nominal plus the two anchor nuisance blocks.
    R: np.ndarray
    p: np.ndarray
    v: np.ndarray
    b_a: np.ndarray
    b_g: np.ndarray
    P: np.ndarray
    # Visual anchor state and its two nuisance offsets.
    R_vk: np.ndarray
    p_vk: np.ndarray
    P_theta_vk: np.ndarray
    P_p_vk: np.ndarray
    c_p: np.ndarray
    c_t: np.ndarray
    # Bookkeeping. These are not part of the covariance and are deliberately
    # excluded from every state/measurement Jacobian, so they are typed as the
    # scalars they are rather than forced into the ndarray type.
    vision_updates: int
    gnss_grants_since_verified: int
    vision_keyframe_set: bool
    anchor_snapshot: _AnchorSnapshot | None
    # The estimates of the two Gauss-Markov states (ADR-0034). Present only with ``vision_gm_error`` on, so the
    # state of a filter without the model has exactly the entries it always had.
    e_rot: NotRequired[np.ndarray]
    e_trans: NotRequired[np.ndarray]
    # The estimate of the correlated GNSS error. Present only with ``gnss_gm_error`` on.
    e_gnss: NotRequired[np.ndarray]


#: Which state block each measurement channel may have inflated, used to place
#: adaptive covariance inflation (ADR-0006).
#:
#: GNSS only, and the restriction is deliberate on two grounds.
#:
#: Units. ``reacq_sigma_m`` and ``max_drift_sigma_mps`` are metres and metres per
#: second, and the drift bound is a statement about dead-reckoned *translation*.
#: The visual anchor blocks are pose offsets in metres and radians, and a
#: translational drift rate says nothing about how far an attitude offset can
#: legitimately have moved. Adding a metre-derived variance to ``_IDX_CT`` would
#: be a dimensional mistake that still produced a valid covariance, so nothing
#: downstream would have objected.
#:
#: Evidence. Blocker B5 is a GNSS re-acquisition problem and the measurements
#: that fix it are on this channel. The visual channels are the ones that
#: produced the self-confirmation failure in ADR-0001, and loosening the filter
#: on the channel that is known to be able to lie about its own uncertainty is
#: the wrong direction to move without evidence that it is needed.
#:
#: A channel added here needs a matching unit and a matching evidence base, not
#: just a row in the table.
_FDIR_INFLATION_BLOCK = {
    "gnss": (3, 4, 5),
}

#: Mahalanobis radius, in standard deviations, beyond which a second GNSS grant in
#: one outage is refused because the fix disagrees with the anchor frozen when the
#: outage began (ADR-0008). The test is on the squared distance, so the threshold
#: compared against is ``_SPOOF_CROSS_CHECK_SIGMA ** 2`` (225.0 at 15 sigma).
_SPOOF_CROSS_CHECK_SIGMA = 15.0


@dataclass
class InitialState:
    """Where a run starts, when it does not start at the origin at rest.

    The default start is the identity pose at rest with zero biases, which is wrong for any recorded
    sequence and no longer how the synthetic benchmark starts (it passes the true initial state plus a
    draw from the declared prior, ADR-0027). A caller that knows the pose,
    velocity and biases at the first sample (from a reference trajectory, or from an initial
    alignment) passes them here. The covariance is not part of it: the declared
    ``initial_*_sigma`` terms in :class:`EskfConfig` still say how far from the truth the
    start is allowed to be.
    """

    R: np.ndarray
    p: np.ndarray
    v: np.ndarray = field(default_factory=lambda: np.zeros(3))
    b_a: np.ndarray = field(default_factory=lambda: np.zeros(3))
    b_g: np.ndarray = field(default_factory=lambda: np.zeros(3))

    def __post_init__(self) -> None:
        self.R = np.asarray(self.R, float).reshape(3, 3)
        self.p = np.asarray(self.p, float).reshape(3)
        self.v = np.asarray(self.v, float).reshape(3)
        self.b_a = np.asarray(self.b_a, float).reshape(3)
        self.b_g = np.asarray(self.b_g, float).reshape(3)
        if not np.allclose(self.R @ self.R.T, np.eye(3), atol=1e-6):
            raise ValueError("InitialState.R is not a rotation matrix")


#: Named assumptions about the visual noise, as multiples of the noise a front end measures. They exist so that the
#: opt-in clone does not depend on a number found in a page. ``measured-front-end`` is four times: with the errors of
#: a two-view feature tracker replayed from real frames, the clone met the calibration gate in all six windows measured
#: at four times and in two of six at the measured size (ADR-0024, ``docs/real_front_end.md``). It is an empirical
#: value, not a derived one, and it is shown for that front end on those windows.
VISION_NOISE_PRESETS: dict[str, float] = {"measured-front-end": 4.0}


@dataclass
class EskfConfig:
    """Tuning and noise for the filter, in physical units."""

    imu_noise: ImuNoiseModel
    gnss_position_sigma_m: float = 0.8
    #: ``None`` uses ``gnss_position_sigma_m`` on all three axes. A number declares a different 1-sigma for the
    #: vertical axis only, for a receiver whose height is much worse than its horizontal position.
    gnss_vertical_sigma_m: float | None = None
    #: False weights every fix with the two sigmas above. True weights each fix with the variances in its own
    #: ``GnssFix.cov`` when it has them, for a receiver that reports an error estimate with every fix. Simulated
    #: fixes also carry a covariance, so this stays off unless a caller asks for it. ``GnssFix.cov`` holds three
    #: variances per fix (a diagonal), so a correlation between axes, east-north for example, cannot be expressed.
    gnss_per_fix_covariance: bool = False
    #: The smallest 1-sigma, in metres, that the per-fix path will believe on any axis: each per-fix variance is raised
    #: to at least this value squared. A receiver that reports a variance of zero claims a perfect fix, and the filter
    #: would believe it. The floor is used only when ``gnss_per_fix_covariance`` is True, so it changes no default run.
    #: A variance that is negative, NaN or infinite is not floored: it raises ``ValueError``, because it is a defect in
    #: the data and not a fault of the receiver. Must be finite and positive.
    gnss_per_fix_min_sigma_m: float = 0.01
    gnss_enabled: bool = True
    #: Off by default, and the reason is a known limitation rather than caution
    #: about the code: the filter is badly overconfident when vision has to
    #: carry the solution through a GNSS outage, and also with vision alone,
    #: where nothing constrains the absolute position. Enabling it by default
    #: would hand a caller a filter that reports centimetres of uncertainty
    #: while being metres wrong. The measurements are the ``outage_visual`` and
    #: ``vision_only`` rows of ``docs/results.md``. The module docstring says why
    #: closing that gap needs a pose graph.
    vision_enabled: bool = False
    vision_rot_sigma_deg: float = 0.35
    vision_trans_sigma_m: float = 0.05
    #: How many accepted visual updates pass before the anchor pose is
    #: re-committed. 1 (the default) re-commits the anchor at every visual
    #: update, so each measurement compares consecutive frames. This is the
    #: classic visual odometry setup and it measures best, because the anchor
    #: error starts from a fresh declared prior every frame instead of
    #: accumulating. ``None`` anchors once and never moves it, which makes the
    #: anchor error a single unknown that every measurement shares; that
    #: measures worse and is kept for the regression tests.
    vision_keyframe_interval: int | None = 1
    #: Whether the anchor error is carried as an estimated state (correct) or
    #: treated as extra measurement noise (incorrect, kept only so the failure
    #: can be reproduced). See the module docstring.
    vision_anchor_modelled: bool = True
    #: Declared 1-sigma on a stored anchor position, in metres. This is a
    #: property of the visual front end, not of the navigation filter, so it is
    #: declared rather than derived from the filter's own covariance.
    anchor_pos_sigma_m: float = 1.0
    #: Declared 1-sigma on the anchor rotation nuisance, in degrees. What it
    #: seeds depends on the visual model: a body-frame relative-rotation
    #: perturbation in the anchor model, a stored-attitude error in the clone
    #: model.
    anchor_rot_sigma_deg: float = 5.0
    #: Random-walk strength on the stored anchor, in m per square-root second and deg per square-root
    #: second: the variance of the drift grows by this squared every second (``sigma^2 dt`` in Q), so
    #: the unit is not per second. Zero by default: an anchor held for a short run is best modelled
    #: as a constant error. Raise it when the anchor is held long enough for front-end drift to
    #: dominate, which is what makes a long vision-only run grow its position uncertainty instead of
    #: holding it frozen. These were named ``anchor_pos_drift_sigma_m_s`` and
    #: ``anchor_rot_drift_sigma_deg_s`` until the rename (P5-05); the old names are still accepted.
    anchor_pos_drift_sigma_m_sqrt_s: float = 0.0
    anchor_rot_drift_sigma_deg_sqrt_s: float = 0.0
    #: Reject an update if its squared Mahalanobis distance exceeds gate_sigma**2 times
    #: the measurement dimension. Zero disables this gate and leaves FDIR unchanged.
    gate_sigma: float = 5.0
    #: Chi-square fault detection, isolation and recovery (ADR-0005).
    #:
    #: Default-enabled, and separately from ``gate_sigma`` above rather than
    #: instead of it. The two answer different questions and the distinction is
    #: load-bearing: ``gate_sigma`` is a per-update residual test with a threshold
    #: chosen by hand, whose only observable consequence is a rejection counter,
    #: while FDIR carries the false-alarm rate with the threshold and adds the
    #: isolation and recovery state that makes a rejection mean something. A
    #: spoofed fix is rejected by both; only FDIR notices that the sensor has
    #: stopped producing good data at all.
    fdir_config: FdirConfig = field(default_factory=FdirConfig)
    gravity: np.ndarray | None = None
    initial_pos_sigma_m: float = 1.0
    initial_vel_sigma_m_s: float = 0.5
    initial_rot_sigma_deg: float = 2.0
    initial_bias_sigma: float = 0.0
    #: Initial 1-sigma of the gyro bias (rad/s) and of the accelerometer bias (m/s^2) on their own.
    #: ``None`` uses ``initial_bias_sigma`` for that bias, which is one number for two units.
    initial_gyro_bias_sigma: float | None = None
    initial_accel_bias_sigma: float | None = None
    #: How IMU white noise enters the process covariance. ``"textbook"`` is the default (ADR-0014).
    #: ``"legacy"`` is the original form, kept so the old behaviour can be reproduced:
    #: ``sigma_a^2 dt^3 / 3`` on position and no white noise on velocity. Its attitude
    #: term ``sigma_g^2 dt^3 / 3`` has units of rad² s², so it is dimensionally inconsistent.
    #: ``"textbook"`` discretises continuous white noise on the error-state model. It uses
    #: ``sigma_g^2 dt`` on attitude, and ``sigma_a^2 dt`` on velocity with the position terms
    #: ``dt^3 / 3`` and ``dt^2 / 2`` that go with it.
    process_noise_form: str = "textbook"
    #: How the previous visual pose is carried. ``"anchor"`` (the default) stores a raw copy with a declared
    #: uncertainty and zero correlation with the live state (ADR-0001). ``"clone"`` is a spike for blocker B1:
    #: the previous pose is a stochastic clone, six error states that start perfectly correlated with the live
    #: pose, propagate with it, and enter the relative-pose measurement through their own Jacobians. It is
    #: behind a flag so the anchor model stays as the control.
    vision_model: str = "anchor"
    #: An adaptive scale on the clone's visual measurement covariance (ADR-0031), one scalar for the rotation block and
    #: one for the translation block. Off by default; with it off every output is byte-identical to the previous
    #: behaviour. It applies only to ``vision_model="clone"`` and is not used together with a noise preset. The scale
    #: is a catch-all for model error in the visual channel, not an estimate of the sensor's noise. Every visual update
    #: contributes to it, whether the gate accepted the update or not (ADR-0032).
    vision_adaptive_scale: bool = False
    #: The forgetting time of the scale, in seconds. PLACEHOLDER: the default is one point of the grid that ADR-0031
    #: fixes, and the tuning package decides it.
    vision_scale_tau_s: float = 5.0
    #: The lower bound of the scale. PLACEHOLDER, as above. It must be at most 1 so the scale can reach the
    #: conservative regime.
    vision_scale_min: float = 0.5
    #: The upper bound of the scale. PLACEHOLDER, as above. It must be at least 1.
    vision_scale_max: float = 8.0
    #: A Gauss-Markov model of the temporally correlated part of the visual measurement error (ADR-0034): six more error
    #: states, ``e_rot`` and ``e_trans``, one per axis of the rotation and translation measurement. Each is a
    #: first-order Gauss-Markov process with correlation time ``vision_gm_tau_s`` and stationary standard deviation
    #: ``sqrt(vision_gm_rho)`` times the declared base sigma of the block. The measurement models gain the matching
    #: ``e`` term, and the white part of each block has variance ``(1 - vision_gm_rho)`` times the declared sigma
    #: squared, so the total declared variance stays what it was. Off by default, and with it off every output is
    #: byte-identical to the previous behaviour. It applies only to ``vision_model="clone"`` and is refused together
    #: with ``vision_adaptive_scale``, and by the benchmark together with a noise preset. The model is a correlation
    #: that is declared in advance. It is not an estimate of the correlation from the data.
    vision_gm_error: bool = False
    #: The correlation time of the two Gauss-Markov states, in seconds. PLACEHOLDER: the default is one point of the
    #: grid that ADR-0034 fixes, and the tuning package decides it. Must be finite and positive.
    vision_gm_tau_s: float = 1.0
    #: The share of the declared visual error variance that is correlated, strictly between 0 and 1. PLACEHOLDER, as
    #: above. At 1 the white part of the measurement covariance would be singular, and the grid of ADR-0034 stops at
    #: 0.9.
    vision_gm_rho: float = 0.5
    #: A Gauss-Markov model of a time-correlated GNSS position error (issue #244, in the style of ADR-0034): three more
    #: error states, ``e_gnss``, one per axis. Each is a first-order Gauss-Markov process with correlation time
    #: ``gnss_gm_tau_s`` and stationary standard deviation ``gnss_gm_sigma_m``, and the GNSS measurement becomes
    #: ``p + e + n``. The white part ``n`` keeps the declared GNSS variance, so the amplitude is added on top of it.
    #: Off by default, and with it off every output is byte-identical to the previous behaviour. Refused together
    #: with ``vision_gm_error``. The correlation is declared in advance. It is not estimated from the data.
    gnss_gm_error: bool = False
    #: The correlation time in seconds. PLACEHOLDER until a run declares it. Must be finite and positive.
    gnss_gm_tau_s: float = 30.0
    #: The stationary standard deviation in metres, per axis. PLACEHOLDER as above. Must be finite and positive.
    gnss_gm_sigma_m: float = 1.5
    #: Deprecated names of the two drift strengths above. The constructor accepts them and does not store them, so
    #: reading them gives ``None``: use the new names.
    anchor_pos_drift_sigma_m_s: InitVar[float | None] = None
    anchor_rot_drift_sigma_deg_s: InitVar[float | None] = None

    def __post_init__(
        self, anchor_pos_drift_sigma_m_s: float | None, anchor_rot_drift_sigma_deg_s: float | None
    ) -> None:
        if not (math.isfinite(self.gnss_per_fix_min_sigma_m) and self.gnss_per_fix_min_sigma_m > 0.0):
            raise ValueError(
                f"gnss_per_fix_min_sigma_m must be finite and positive, got {self.gnss_per_fix_min_sigma_m!r}"
            )
        if not (math.isfinite(self.vision_scale_tau_s) and self.vision_scale_tau_s > 0.0):
            raise ValueError(f"vision_scale_tau_s must be finite and positive, got {self.vision_scale_tau_s!r}")
        if not (
            math.isfinite(self.vision_scale_min)
            and math.isfinite(self.vision_scale_max)
            and 0.0 < self.vision_scale_min <= 1.0 <= self.vision_scale_max
        ):
            raise ValueError(
                "vision_scale_min and vision_scale_max must be finite and satisfy 0 < vision_scale_min <= 1 <= "
                f"vision_scale_max, got {self.vision_scale_min!r} and {self.vision_scale_max!r}"
            )
        if self.vision_adaptive_scale and self.vision_model != "clone":
            raise ValueError(
                f"vision_adaptive_scale applies only to vision_model 'clone', got vision_model {self.vision_model!r}"
            )
        if not (math.isfinite(self.vision_gm_tau_s) and self.vision_gm_tau_s > 0.0):
            raise ValueError(f"vision_gm_tau_s must be finite and positive, got {self.vision_gm_tau_s!r}")
        if not (math.isfinite(self.vision_gm_rho) and 0.0 < self.vision_gm_rho < 1.0):
            raise ValueError(f"vision_gm_rho must be strictly between 0 and 1, got {self.vision_gm_rho!r}")
        if not (math.isfinite(self.gnss_gm_tau_s) and self.gnss_gm_tau_s > 0.0):
            raise ValueError(f"gnss_gm_tau_s must be finite and positive, got {self.gnss_gm_tau_s!r}")
        if not (math.isfinite(self.gnss_gm_sigma_m) and self.gnss_gm_sigma_m > 0.0):
            raise ValueError(f"gnss_gm_sigma_m must be finite and positive, got {self.gnss_gm_sigma_m!r}")
        if self.gnss_gm_error and self.vision_gm_error:
            raise ValueError(
                "gnss_gm_error and vision_gm_error cannot be used together: they share the extra-state slot"
            )
        if self.vision_gm_error and self.vision_model != "clone":
            raise ValueError(
                f"vision_gm_error applies only to vision_model 'clone', got vision_model {self.vision_model!r}"
            )
        if self.vision_gm_error and self.vision_adaptive_scale:
            raise ValueError(
                "vision_gm_error and vision_adaptive_scale cannot be used together: the adaptive scale would also "
                "scale the correlated part of the error that the Gauss-Markov states model (ADR-0034)"
            )
        for old, new, value in (
            ("anchor_pos_drift_sigma_m_s", "anchor_pos_drift_sigma_m_sqrt_s", anchor_pos_drift_sigma_m_s),
            ("anchor_rot_drift_sigma_deg_s", "anchor_rot_drift_sigma_deg_sqrt_s", anchor_rot_drift_sigma_deg_s),
        ):
            if value is None:
                continue
            current = getattr(self, new)
            if current != 0.0 and float(value) != current:
                raise TypeError(f"{old} is the old name of {new}; they were given different values")
            warnings.warn(f"{old} is deprecated; use {new}", DeprecationWarning, stacklevel=3)
            setattr(self, new, float(value))

    def as_dict(self) -> dict[str, object]:
        # The GNSS Gauss-Markov settings are listed only when the model is on, so the hash of every existing config
        # stays what it was.
        gnss_gm: dict[str, object] = (
            {"gnss_gm_error": True, "gnss_gm_tau_s": self.gnss_gm_tau_s, "gnss_gm_sigma_m": self.gnss_gm_sigma_m}
            if self.gnss_gm_error
            else {}
        )
        return {
            **gnss_gm,
            "imu_noise": self.imu_noise.as_dict(),
            "gnss_position_sigma_m": self.gnss_position_sigma_m,
            "gnss_vertical_sigma_m": self.gnss_vertical_sigma_m,
            "gnss_per_fix_covariance": self.gnss_per_fix_covariance,
            "gnss_per_fix_min_sigma_m": self.gnss_per_fix_min_sigma_m,
            "gnss_enabled": self.gnss_enabled,
            "vision_enabled": self.vision_enabled,
            "vision_rot_sigma_deg": self.vision_rot_sigma_deg,
            "vision_trans_sigma_m": self.vision_trans_sigma_m,
            "vision_keyframe_interval": self.vision_keyframe_interval,
            "vision_anchor_modelled": self.vision_anchor_modelled,
            # The anchor prior and its drift are what decide whether a long
            # visual run stays calibrated, so they belong in the serialised
            # config. Omitting them makes a config hash and a YAML round trip
            # agree with each other while both disagree with the filter.
            "anchor_pos_sigma_m": self.anchor_pos_sigma_m,
            "anchor_rot_sigma_deg": self.anchor_rot_sigma_deg,
            "anchor_pos_drift_sigma_m_sqrt_s": self.anchor_pos_drift_sigma_m_sqrt_s,
            "anchor_rot_drift_sigma_deg_sqrt_s": self.anchor_rot_drift_sigma_deg_sqrt_s,
            "gate_sigma": self.gate_sigma,
            # FDIR belongs in the serialised config: it decides which updates
            # enter the filter, so a config hash that omits it describes a
            # different filter. Same reasoning as the anchor blocks above.
            "fdir_config": self.fdir_config.as_dict(),
            # Runtime-read (see __init__): a non-None gravity replaces GRAVITY,
            # so leaving it out makes two different filters serialise and hash
            # identically while integrating differently.
            "gravity": None if self.gravity is None else np.asarray(self.gravity, float).tolist(),
            "initial_pos_sigma_m": self.initial_pos_sigma_m,
            "initial_vel_sigma_m_s": self.initial_vel_sigma_m_s,
            "initial_rot_sigma_deg": self.initial_rot_sigma_deg,
            "initial_bias_sigma": self.initial_bias_sigma,
            "initial_gyro_bias_sigma": self.initial_gyro_bias_sigma,
            "initial_accel_bias_sigma": self.initial_accel_bias_sigma,
            "process_noise_form": self.process_noise_form,
            "vision_model": self.vision_model,
            "vision_adaptive_scale": self.vision_adaptive_scale,
            "vision_scale_tau_s": self.vision_scale_tau_s,
            "vision_scale_min": self.vision_scale_min,
            "vision_scale_max": self.vision_scale_max,
            "vision_gm_error": self.vision_gm_error,
            "vision_gm_tau_s": self.vision_gm_tau_s,
            "vision_gm_rho": self.vision_gm_rho,
        }


def _reset_jacobian(dx: np.ndarray, clone: bool = False, n: int = _N_STATES) -> np.ndarray:
    """First-order reset Jacobian ``G`` for an injected correction ``dx``.

    With the convention ``R_true = R Exp(dtheta)``, injecting ``a`` sets ``R+ = R Exp(a)``, so
    the error after the reset is ``Log(Exp(-a) Exp(dtheta))``. Its derivative at ``dtheta = a``
    is the right Jacobian ``J_r(a) = I - 0.5 [a]x + O(|a|^2)``; ``G`` keeps the first-order part.
    The clone attitude is injected the same way (``R_vk Exp(dx[c_t])``), so its block has the
    same form. The anchor model does not inject ``dx[c_t]`` (CN-003), so its block stays the
    identity. Pinned against finite differences by
    ``test_attitude_reset_jacobian_is_the_exact_derivative`` and
    ``test_clone_reset_jacobian_is_the_exact_derivative``. ``n`` is the size of the state: the Gauss-Markov states of
    the visual error (ADR-0034) are additive, so their rows and columns of ``G`` are the identity.
    """
    G = np.eye(n)
    G[_IDX_THETA, _IDX_THETA] = np.eye(3) - 0.5 * _skew(dx[_IDX_THETA])
    if clone:
        G[_IDX_CT, _IDX_CT] = np.eye(3) - 0.5 * _skew(dx[_IDX_CT])
    return G


class ErrorStateKalmanFilter:
    """21-state error-state Kalman filter over a timestamped IMU stream."""

    name = "eskf"

    def __init__(self, config: EskfConfig) -> None:
        self.cfg = config
        #: Whether the Gauss-Markov states of the visual error are in the filter (ADR-0034), and so how many error
        #: states there are: 21 without them, 27 with them. Fixed here, from the config, for the life of the filter.
        self._gm = bool(config.vision_gm_error)
        #: Whether the Gauss-Markov states of the GNSS error are in the filter (issue #244): 24 states with them.
        self._gg = bool(config.gnss_gm_error)
        self._n = _N_STATES + _N_GM if self._gm else _N_STATES + _N_GG if self._gg else _N_STATES
        self.g = GRAVITY.copy() if config.gravity is None else np.asarray(config.gravity, float)
        self.fdir = FdirManager(config.fdir_config)
        self.fdir_inflations = 0
        #: The two adaptive scales of ADR-0031 (rotation, translation), made fresh at the start of each run when
        #: ``vision_adaptive_scale`` is on, and ``None`` otherwise.
        self._vision_scales: tuple[VisualScale, VisualScale] | None = None
        #: (t, residual, S) for every GNSS fix, before any gating (separability study).
        self.gnss_innovations: list[tuple[float, np.ndarray, np.ndarray]] = []
        #: (t, gyro bias, accel bias) estimate at every GNSS fix, before the update (fault classification study).
        self.bias_log: list[tuple[float, np.ndarray, np.ndarray]] = []

    # -- state ---------------------------------------------------------------

    def _initial_state(self) -> FilterState:
        """The state a run starts from: identity pose at rest, zero biases, declared prior."""
        state: FilterState = {
            "R": np.eye(3),
            "p": np.zeros(3),
            "v": np.zeros(3),
            "b_a": np.zeros(3),
            "b_g": np.zeros(3),
            "P": self._initial_covariance(),
            "R_vk": np.eye(3),
            "p_vk": np.zeros(3),
            "P_theta_vk": np.zeros((3, 3)),
            "P_p_vk": np.zeros((3, 3)),
            "c_p": np.zeros(3),
            "c_t": np.zeros(3),
            "vision_updates": 0,
            "gnss_grants_since_verified": 0,
            "vision_keyframe_set": False,
            "anchor_snapshot": None,
        }
        if self._gm:
            # The estimates of the correlated visual error start at zero (ADR-0034).
            state["e_rot"] = np.zeros(3)
            state["e_trans"] = np.zeros(3)
        if self._gg:
            state["e_gnss"] = np.zeros(3)
        return state

    def _gm_sigmas(self) -> tuple[float, float]:
        """The stationary standard deviations of ``e_rot`` (rad) and ``e_trans`` (m): ``sqrt(rho)`` times the base.

        The base sigma is the declared one of the block, ``vision_rot_sigma_deg`` and ``vision_trans_sigma_m``
        (ADR-0034).
        """
        root = math.sqrt(self.cfg.vision_gm_rho)
        return root * math.radians(self.cfg.vision_rot_sigma_deg), root * self.cfg.vision_trans_sigma_m

    def _initial_covariance(self) -> np.ndarray:
        cfg = self.cfg
        P = np.zeros((self._n, self._n))
        r = np.deg2rad(cfg.initial_rot_sigma_deg) ** 2
        P[_IDX_THETA, _IDX_THETA] = np.eye(3) * r
        P[_IDX_P, _IDX_P] = np.eye(3) * cfg.initial_pos_sigma_m**2
        P[_IDX_V, _IDX_V] = np.eye(3) * cfg.initial_vel_sigma_m_s**2
        gyro_sigma = cfg.initial_bias_sigma if cfg.initial_gyro_bias_sigma is None else cfg.initial_gyro_bias_sigma
        accel_sigma = cfg.initial_bias_sigma if cfg.initial_accel_bias_sigma is None else cfg.initial_accel_bias_sigma
        P[_IDX_BG, _IDX_BG] = np.eye(3) * gyro_sigma**2
        P[_IDX_BA, _IDX_BA] = np.eye(3) * accel_sigma**2
        # The anchor exists only once a visual update has committed one, and its
        # uncertainty then comes from the commit itself (see
        # _commit_anchor_covariance) plus the drift random walk. Seeding it here
        # with a prior would be a claim the filter has not earned.
        if self._gm:
            # The Gauss-Markov states of the visual error start at zero, with their stationary variance (ADR-0034).
            sigma_rot, sigma_trans = self._gm_sigmas()
            P[_IDX_ER, _IDX_ER] = np.eye(3) * sigma_rot**2
            P[_IDX_ET, _IDX_ET] = np.eye(3) * sigma_trans**2
        if self._gg:
            P[_IDX_EG, _IDX_EG] = np.eye(3) * cfg.gnss_gm_sigma_m**2
        return P

    def _commit_anchor_covariance(self, P: np.ndarray) -> None:
        """Give a freshly committed anchor a declared uncertainty.

        The value is a configuration input, not something read back out of the
        filter's own covariance. That distinction is the whole point. An anchor
        is a raw stored pose whose quality comes from the visual front end, not
        from the navigation filter, so the only honest way to say how well it is
        known is to declare it. Seeding it from ``P`` instead is circular: the
        covariance is small precisely because the filter has been over-trusting
        updates, so the next anchor inherits the overconfidence and the collapse
        compounds across re-commits.

        The cross-covariance with the navigation states is deliberately zero, and
        that deserves a warning rather than a shrug. The information a visual
        measurement carries about *absolute* position is the Schur complement

            P_pp - P_pc P_cc^-1 P_cp

        and with ``P_pc == 0`` this collapses to ``P_pp``: the measurement acts
        as though the anchor did not exist and drives the position covariance
        down by the full nominal amount. The alternative -- declaring the anchor
        perfectly correlated with the pose it was copied from -- makes the
        Schur complement vanish, which is arguably more honest about the very
        first measurement but is exactly degenerate, so the filter is not
        positive semidefinite in practice. See the module docstring: this is the
        structural limitation of single-anchor ESKF relative-pose fusion, and it
        is why the remaining vision-only overconfidence is not a tuning problem.
        """
        if self.cfg.vision_model == "clone":
            # A clone is a copy of the live pose, so its error is the live pose's error: the clone blocks take the
            # rows and columns of the position and attitude blocks, cross terms with every other state included.
            # P' = T P T^T with T copying rows 3:6 to 15:18 and rows 0:3 to 18:21. The rows of any other state are the
            # identity, so the Gauss-Markov states of the visual error (ADR-0034) are not touched: neither their
            # estimates nor their covariance blocks nor their correlation with the live state. Their correlation with
            # the clone is rebuilt from the live pose's, like every other state's.
            T = np.eye(self._n)
            T[_IDX_CP, :] = 0.0
            T[_IDX_CT, :] = 0.0
            T[_IDX_CP, _IDX_P] = np.eye(3)
            T[_IDX_CT, _IDX_THETA] = np.eye(3)
            P[:, :] = T @ P @ T.T
            return
        for blk in (_IDX_CP, _IDX_CT):
            P[blk, :] = 0.0
            P[:, blk] = 0.0
        if not self.cfg.vision_anchor_modelled:
            return
        P[_IDX_CP, _IDX_CP] = np.eye(3) * self.cfg.anchor_pos_sigma_m**2
        P[_IDX_CT, _IDX_CT] = np.eye(3) * np.deg2rad(self.cfg.anchor_rot_sigma_deg) ** 2

    def _process_noise(self, dt: float) -> np.ndarray:
        """Discrete process noise, in the form chosen by ``process_noise_form``.

        The default, ``"textbook"`` (ADR-0014), is ``sigma_g^2 dt`` on attitude and
        ``sigma_a^2 dt`` on velocity, with the position terms ``dt^3 / 3`` and
        ``dt^2 / 2`` that go with it. ``"legacy"`` is ``sigma_g^2 dt^3 / 3`` on
        attitude and ``sigma_a^2 dt^3 / 3`` on position, and nothing on velocity.
        In both forms the bias random walks are ``sigma_bg^2 dt`` and
        ``sigma_ba^2 dt``, and the anchor error states get their own drift terms
        when the anchor is modelled. See the field comment on
        ``process_noise_form``.
        """
        n = self.cfg.imu_noise
        d = float(dt)
        Q = np.zeros((self._n, self._n))
        rg = n.gyro_noise_density**2
        ra = n.accel_noise_density**2
        if self.cfg.vision_model not in ("anchor", "clone"):
            raise ValueError(f"vision_model must be 'anchor' or 'clone', got {self.cfg.vision_model!r}")
        form = self.cfg.process_noise_form
        if form not in ("legacy", "textbook"):
            raise ValueError(f"process_noise_form must be 'legacy' or 'textbook', got {form!r}")
        if form == "textbook":
            if rg > 0.0:
                Q[_IDX_THETA, _IDX_THETA] = np.eye(3) * (rg * d)
            if ra > 0.0:
                eye = np.eye(3)
                Q[_IDX_V, _IDX_V] = eye * (ra * d)
                Q[_IDX_P, _IDX_P] = eye * (ra * d**3 / 3.0)
                Q[_IDX_P, _IDX_V] = eye * (ra * d**2 / 2.0)
                Q[_IDX_V, _IDX_P] = eye * (ra * d**2 / 2.0)
        else:
            if rg > 0.0:
                Q[_IDX_THETA, _IDX_THETA] = np.eye(3) * (rg * d**3 / 3.0)
            if ra > 0.0:
                Q[_IDX_P, _IDX_P] = np.eye(3) * (ra * d**3 / 3.0)
        if n.gyro_bias_rw > 0.0:
            Q[_IDX_BG, _IDX_BG] = np.eye(3) * (n.gyro_bias_rw**2 * d)
        if n.accel_bias_rw > 0.0:
            Q[_IDX_BA, _IDX_BA] = np.eye(3) * (n.accel_bias_rw**2 * d)
        # The anchor does not move, but its *error* does: a visual anchor
        # drifts. Without this the pose/anchor correlation set at the commit
        # never decays, the Schur complement above stays pinned at zero, and
        # the relative measurements never regain any power over absolute
        # position -- the filter would coast on the IMU alone no matter how many
        # visual updates arrived.
        if self.cfg.vision_anchor_modelled and self.cfg.vision_model != "clone":
            sp = self.cfg.anchor_pos_drift_sigma_m_sqrt_s
            st = np.deg2rad(self.cfg.anchor_rot_drift_sigma_deg_sqrt_s)
            if sp > 0.0:
                Q[_IDX_CP, _IDX_CP] += np.eye(3) * (sp**2 * d)
            if st > 0.0:
                Q[_IDX_CT, _IDX_CT] += np.eye(3) * (st**2 * d)
        if self._gm:
            # Gauss-Markov process noise (ADR-0034): sigma_e^2 (1 - a^2) with a = exp(-dt / tau), from the exact
            # exponential and not from 1 - dt / tau. -expm1(-2 dt / tau) is 1 - a^2 without the cancellation.
            sigma_rot, sigma_trans = self._gm_sigmas()
            keep = -math.expm1(-2.0 * d / self.cfg.vision_gm_tau_s)
            Q[_IDX_ER, _IDX_ER] = np.eye(3) * (sigma_rot**2 * keep)
            Q[_IDX_ET, _IDX_ET] = np.eye(3) * (sigma_trans**2 * keep)
        if self._gg:
            keep = -math.expm1(-2.0 * d / self.cfg.gnss_gm_tau_s)
            Q[_IDX_EG, _IDX_EG] = np.eye(3) * (self.cfg.gnss_gm_sigma_m**2 * keep)
        return Q

    @staticmethod
    def _transition(R: np.ndarray, omega: np.ndarray, accel: np.ndarray, dt: float, n: int = _N_STATES) -> np.ndarray:
        a = np.asarray(accel, float)
        F = np.eye(n)
        F[_IDX_P, _IDX_V] += np.eye(3) * dt
        F[_IDX_V, _IDX_THETA] += -R @ _skew(a) * dt
        F[_IDX_V, _IDX_BA] += -R * dt
        F[_IDX_THETA, _IDX_THETA] = rot_exp(-np.asarray(omega, float) * dt)
        F[_IDX_THETA, _IDX_BG] += -np.eye(3) * dt
        return F

    def _propagate(self, x: FilterState, accel: np.ndarray, gyro: np.ndarray, dt: float) -> None:
        R, p, v, ba, bg = x["R"], x["p"], x["v"], x["b_a"], x["b_g"]
        a_meas = accel - ba
        w_meas = gyro - bg
        a_world = R @ a_meas + self.g
        p_new = p + v * dt + 0.5 * a_world * dt * dt
        v_new = v + a_world * dt
        R_new = R @ rot_exp(w_meas * dt)
        F = self._transition(R, w_meas, a_meas, dt, self._n)
        if self._gm:
            # Each Gauss-Markov state decays by a = exp(-dt / tau) per step (ADR-0034). The estimate and its covariance
            # row and column go with the same factor, and the process noise above adds back what the decay removes.
            coeff = math.exp(-dt / self.cfg.vision_gm_tau_s)
            F[_IDX_ER, _IDX_ER] = np.eye(3) * coeff
            F[_IDX_ET, _IDX_ET] = np.eye(3) * coeff
            x["e_rot"] = coeff * x["e_rot"]
            x["e_trans"] = coeff * x["e_trans"]
        if self._gg:
            coeff = math.exp(-dt / self.cfg.gnss_gm_tau_s)
            F[_IDX_EG, _IDX_EG] = np.eye(3) * coeff
            x["e_gnss"] = coeff * x["e_gnss"]
        x["R"], x["p"], x["v"] = R_new, p_new, v_new
        x["P"] = F @ x["P"] @ F.T + self._process_noise(dt)

    # -- updates -------------------------------------------------------------

    def _update(
        self,
        x: FilterState,
        residual: np.ndarray,
        H: np.ndarray,
        Rcov: np.ndarray,
        sensor: str = "unknown",
        t_s: float = 0.0,
        p_meas: np.ndarray | None = None,
    ) -> tuple[bool, float]:
        """Standard linear KF update followed by the error-state reset.

        The innovation covariance ``S = H P H^T + R`` and the residual are
        computed here and handed to the FDIR manager before anything is applied
        (ADR-0005). A rejected update returns without touching the state or the
        covariance: the prediction stands and ``P^+ = P^-``. That is not a
        detail, because the alternative -- inflating ``R`` until the innovation
        fits -- is the failure ADR-0003 documents, where the filter ends up
        confidently wrong rather than merely uncertain. Not fusing leaves the
        covariance to grow on process noise alone, which is the honest
        consequence of not having a measurement.

        There is one exception, and it is the resolution of blocker B5. A *run*
        of rejections on a trusted channel is not evidence of a bad sensor; it is
        evidence that this filter has become overconfident while displaced, and
        continuing to reject there trades a bounded error for an unbounded one.
        After ``fdir_config.reacq_consecutive_rejections`` consecutive failures
        the manager re-tests the same innovation against a covariance that has
        had ``reacq_sigma_m`` of position uncertainty added to it, and asks the
        estimator to honour that if the re-test passes (ADR-0006). The added
        variance is bounded by ``max_inflation_factor``, applied to the state
        block this channel constrains and not the whole state, and applied before
        the gain so that the fused update is the one the gate cleared. A single
        rejected update is never inflated -- that is the multipath and spoof
        impulse case, and loosening the filter for it is the failure mode this
        package exists to avoid.

        The legacy ``gate_sigma`` test still runs, independently and after, on the
        measurements that passed FDIR. The two are not alternatives: ``gate_sigma``
        is a coarse residual bound whose threshold nobody derived, and FDIR's
        chi-square test is the one with a false-alarm rate attached. Keeping both
        means the existing rejection counters -- which is how the visual-channel
        bug in ADR-0001 was found -- keep meaning what they meant.
        """
        P = x["P"]
        S = H @ P @ H.T + Rcov
        if sensor == "gnss":
            self.gnss_innovations.append((t_s, residual.copy(), S.copy()))
            self.bias_log.append((t_s, np.asarray(x["b_g"]).copy(), np.asarray(x["b_a"]).copy()))

        decision = self._fdir_decision(sensor, residual, S, P, H, t_s)
        if not decision.accepted:
            self._apply_reexpansion(P, decision)
            return False, decision.mahalanobis_sq

        if decision.inflated:
            if sensor == "gnss" and x.get("gnss_grants_since_verified", 0) > 0:
                if p_meas is None:
                    raise ValueError("the frozen-anchor cross-check needs the raw GNSS fix (p_meas)")
                disagrees, d2 = self._frozen_anchor_disagrees(x, p_meas, Rcov)
                if disagrees:
                    return False, d2
            S = self._apply_inflation(x, decision, H, Rcov, sensor)

        # Clean GNSS accept (no inflation) resets the grant counter.
        if sensor == "gnss" and decision.accepted and not decision.inflated:
            x["gnss_grants_since_verified"] = 0

        K = self._kalman_gain(P, H, S)
        if K is None:  # pragma: no cover - defensive
            return False, float("nan")
        # Computed independently of `decision.mahalanobis_sq` rather than reused
        # from it: with FDIR disabled the decision reports 0.0 by design, and the
        # legacy gate still needs the real Mahalanobis distance.
        innov = float(residual @ np.linalg.solve(S, residual))

        dof = residual.shape[0]
        if self.cfg.gate_sigma > 0.0 and innov > (self.cfg.gate_sigma**2) * dof:
            return False, innov
        self._inject_correction(x, K, residual, H, Rcov)
        return True, innov

    def _fdir_decision(
        self,
        sensor: str,
        residual: np.ndarray,
        S: np.ndarray,
        P: np.ndarray,
        H: np.ndarray,
        t_s: float,
    ) -> GatingDecision:
        """Ask the FDIR manager whether this update may be applied, and on what terms."""
        # FDIR first, and always. It is the only stage that records *why* an
        # update did not happen, so anything that can reject must pass through
        # it: a singular S below would otherwise return with no decision object
        # and no counter, leaving a channel that stopped updating for an
        # unrecorded reason. `mahalanobis_sq` already guards non-finite,
        # non-symmetric and ill-conditioned S by returning inf, which the tracker
        # treats as a fault rather than a pass.
        #
        # `evaluate_and_adapt` rather than the bare `check`, because the decision
        # may come back asking for a bounded amount of covariance (ADR-0006). A
        # run of rejections on a trusted channel is evidence that the filter
        # itself is overconfident -- the post-outage re-acquisition case, where
        # the honest fix arrives while the covariance has collapsed -- and
        # rejecting those fixes is how a filter walks itself further from truth
        # while holding the measurements that would correct it.
        block = _FDIR_INFLATION_BLOCK.get(sensor, ())
        return self.fdir.evaluate_and_adapt(
            sensor,
            residual,
            S,
            t_s=t_s,
            P=P,
            H=H,
            block=block,
        )

    def _apply_reexpansion(self, P: np.ndarray, decision: GatingDecision) -> None:
        """Widen the covariance in place when a rejection came with a re-expansion."""
        # A spoof lockout (ADR-0007) refuses the fix *and* widens the
        # covariance, because a filter that has been walked off position
        # must not keep coasting on a covariance that no longer describes
        # where it is. Applied before the early return so the refusal and
        # the re-expansion cannot come apart.
        if decision.reexpanded and decision.reexpansion_block:
            ridx = list(decision.reexpansion_block)
            P[ridx, ridx] += decision.reexpansion_variance
            self.fdir_inflations += 1

    def _frozen_anchor_disagrees(self, x: FilterState, p_meas: np.ndarray, Rcov: np.ndarray) -> tuple[bool, float]:
        """Cross-check a GNSS fix against the visual anchor frozen at outage start.

        ``p_meas`` is the fix as received. It is not reconstructed from the
        residual: with the GNSS Gauss-Markov model the residual already has
        ``e_gnss`` removed, so rebuilding the fix would de-bias it by the
        filter's own estimate and hide the contradiction this check exists to
        find (CN-07).

        Returns ``(disagrees, squared_distance)``. Only applies on second and later
        grants in an episode (ADR-0007): the first grant is the reacquisition; the
        second signals the first did not fix anything (spoof).
        """
        # Use the anchor snapshot from the start of the GNSS outage
        # if available, otherwise fall back to current anchor.
        snap = x.get("anchor_snapshot")
        if snap is not None:
            p_anchor = snap["p_vk"] + snap["c_p"]
            P_p_vk = snap["P_p_vk"]
            P_cp = snap["P_cp"]
        else:
            p_anchor = x["p_vk"] + x["c_p"]
            P_p_vk = x["P_p_vk"]
            P_cp = x["P"][_IDX_CP, _IDX_CP]
        z = p_meas - p_anchor
        # Anchor covariance: P_p_vk + P[c_p, c_p] + Rcov
        P_anchor = P_p_vk + P_cp + Rcov
        try:
            d2 = float(z.T @ np.linalg.solve(P_anchor, z))
        except np.linalg.LinAlgError:
            d2 = float("inf")
        return d2 > _SPOOF_CROSS_CHECK_SIGMA**2, d2

    def _apply_inflation(
        self,
        x: FilterState,
        decision: GatingDecision,
        H: np.ndarray,
        Rcov: np.ndarray,
        sensor: str,
    ) -> np.ndarray:
        """Honour an inflation request in place and return the innovation covariance."""
        # Honour the request before forming the gain, and recompute S from
        # the inflated covariance rather than reusing the value the gate
        # re-tested against. The two are the same matrix by construction --
        # the gate built its re-gate as S + H dP H^T -- so the update below is
        # the one whose distance the verdict was based on. Reusing the old S
        # here would fuse an update the gate had not actually cleared.
        P = x["P"]
        idx = list(decision.inflation_block)
        P[idx, idx] += decision.inflation_variance
        S = H @ P @ H.T + Rcov
        self.fdir_inflations += 1
        if sensor == "gnss":
            x["gnss_grants_since_verified"] = int(x.get("gnss_grants_since_verified", 0)) + 1
        return S

    @staticmethod
    def _kalman_gain(P: np.ndarray, H: np.ndarray, S: np.ndarray) -> np.ndarray | None:
        """Return ``K = P H^T S^-1``, or ``None`` if ``S`` cannot be solved against."""
        try:
            return np.linalg.solve(S, (P @ H.T).T).T
        except np.linalg.LinAlgError:  # pragma: no cover - defensive
            return None

    def _inject_correction(
        self,
        x: FilterState,
        K: np.ndarray,
        residual: np.ndarray,
        H: np.ndarray,
        Rcov: np.ndarray,
    ) -> None:
        """Apply the Joseph covariance update, the attitude reset and the state injection."""
        P = x["P"]
        dx = K @ residual
        dtheta = dx[_IDX_THETA]
        G = _reset_jacobian(dx, clone=self.cfg.vision_model == "clone", n=self._n)
        # Joseph form, then the reset, in that order. The reset is the reason
        # this must happen after the covariance update and not before: the
        # injected rotation changes the linearisation point, and G acting on the
        # Joseph result keeps the matrix symmetric positive semidefinite, while
        # G before the update would reintroduce the asymmetry the Joseph form
        # exists to remove.
        #
        # The textbook shortcut (I - K H) P is symmetric but NOT positive
        # semidefinite: it drops the K R K^T term, so any inconsistency between
        # H and the true sensitivity shows up as a negative eigenvalue instead of
        # a slightly-too-small variance. That is not a rounding curiosity here.
        # With the anchor nuisance states, the position and anchor blocks are
        # near-collinear, and the shortcut drove the smallest eigenvalue negative
        # within two visual updates -- by enough to make the covariance
        # physically meaningless and to break the eigendecomposition that the
        # calibration code relies on.
        I_KH = np.eye(self._n) - K @ H
        x["P"] = G @ (I_KH @ P @ I_KH.T + K @ Rcov @ K.T) @ G.T
        x["R"] = x["R"] @ rot_exp(dtheta)
        x["p"] = x["p"] + dx[_IDX_P]
        x["v"] = x["v"] + dx[_IDX_V]
        x["b_g"] = x["b_g"] + dx[_IDX_BG]
        x["b_a"] = x["b_a"] + dx[_IDX_BA]
        if self.cfg.vision_model == "clone":
            # The clone is a stored pose with a real error state: correct it like the live pose.
            x["R_vk"] = x["R_vk"] @ rot_exp(dx[_IDX_CT])
            x["p_vk"] = x["p_vk"] + dx[_IDX_CP]
        if self._gm:
            # The Gauss-Markov states of the visual error are additive, so the correction goes straight into their
            # estimates, and the reset G above leaves their rows and columns alone (ADR-0034).
            x["e_rot"] = x["e_rot"] + dx[_IDX_ER]
            x["e_trans"] = x["e_trans"] + dx[_IDX_ET]
        if self._gg:
            x["e_gnss"] = x["e_gnss"] + dx[_IDX_EG]
        # The anchor nuisance corrections dx[_IDX_CP] and dx[_IDX_CT] are
        # computed above and deliberately NOT applied. This is not an oversight;
        # it is a recorded limitation, tracked as CN-003 and described in ADR-0001.
        # The independent audit file that first recorded it is not in this repository.
        #
        # Applying them was implemented and measured. It is inert at the shipped
        # configuration, where vision_keyframe_interval == 1 re-commits the anchor
        # immediately after every update and resets both states to zero. Where the
        # anchor is *not* re-committed, applying them makes the filter markedly
        # worse, because c_p and c_t carry no process noise by default: with a
        # persistent anchor they are not identifiable, so a corrected anchor error
        # latches onto whatever persistent discrepancy exists and absorbs the
        # real navigation drift instead of letting the filter correct for it.
        # Measured once on outage_visual with the anchor held fixed: both the
        # error and the mean NEES got much worse. That measurement has no
        # generated source, so its figures are not kept here. Adding anchor drift
        # noise does not rescue it across the range that matters: small drift
        # strengths are still far worse after the fix, and only an implausibly
        # large one turns the result marginally positive.
        #
        # So the defect is real but it is not a one-line omission. Closing it
        # needs an identifiability decision -- constrain the anchor error to a
        # bounded window, re-commit on a schedule, or give it process noise and
        # accept the corresponding loss of relative-measurement power -- not a
        # patch. Until that decision is made, the correction stays unapplied and
        # vision_anchor_modelled must not be described as estimating an anchor
        # error. Tracked in CN-003; do not "fix" this line without reading it.

    def _gnss_update(
        self,
        x: FilterState,
        p_meas: np.ndarray,
        sigma: float,
        t_s: float = 0.0,
        sigma_vertical: float | None = None,
        variance: np.ndarray | None = None,
    ) -> tuple[bool, float]:
        Rcov = np.eye(3) * sigma**2
        if sigma_vertical is not None:
            Rcov[2, 2] = sigma_vertical**2
        if variance is not None:
            per_fix = np.asarray(variance, dtype=float)
            unusable = ~np.isfinite(per_fix) | (per_fix < 0.0)
            if unusable.any():
                axis = int(np.flatnonzero(unusable)[0])
                raise ValueError(
                    f"GNSS per-fix variance is not usable at t={t_s:g} s, axis {axis}: {per_fix[axis]!r}. "
                    "It must be finite and not negative. Drop the fix before it reaches the filter."
                )
            floor = self.cfg.gnss_per_fix_min_sigma_m**2
            Rcov = np.diag(np.maximum(per_fix, floor))
        H = np.zeros((3, self._n))
        H[0, 3] = H[1, 4] = H[2, 5] = 1.0
        predicted = x["p"]
        if self._gg:
            # The fix is the position plus the correlated error plus white noise (issue #244).
            H[:, _IDX_EG] = np.eye(3)
            predicted = predicted + x["e_gnss"]
        return self._update(x, p_meas - predicted, H, Rcov, sensor="gnss", t_s=t_s, p_meas=p_meas)

    def _vision_update(
        self,
        x: FilterState,
        R_rel_meas: np.ndarray,
        t_rel_meas: np.ndarray,
        rot_sigma_deg: float,
        trans_sigma_m: float,
        t_s: float = 0.0,
    ) -> tuple[bool, float, bool]:
        """Apply the rotation and translation halves of a relative-pose fix.

        The measurement is ``T_prev_cur = (R_{i-1}^T R_i, R_{i-1}^T
        (p_i - p_{i-1}))``. Both blocks come from the same transform; the
        rotation is the one of ``T_prev_cur`` and is *not*
        ``R_i R_{i-1}^T``, which belongs to the inverse transform. The
        "previous" side must therefore be the filter
        state saved at the *previous visual update*, not the previous inertial
        tick: at 200 Hz inertial against 20 Hz vision, the previous tick is a
        different pose and using it would compare the current frame with itself.
        The saved keyframe is the filter state *after* the previous visual
        correction, and its error is not zero. The anchor model carries the
        position half as ``c_p`` and the rotation half as ``c_t``, a body-frame
        perturbation of the relative rotation rather than the stored attitude
        error, each with a declared prior, and drops the correlation with the
        live state (ADR-0001). The clone model (``vision_model="clone"``)
        carries both the error and the correlation through the filter's own
        covariance, with ``c_p`` and ``c_t`` as the stored pose's errors.

        Returns ``(ok, normalised innovation, rotation_part_accepted)``.
        """
        if not self.cfg.vision_anchor_modelled and self.cfg.vision_model != "clone":
            # Reproduce the historical filter exactly: the nuisance blocks are
            # present in the state vector but never observed and carry no
            # uncertainty, so they are inert and cannot influence the estimate.
            P = x["P"]
            for blk in (_IDX_CP, _IDX_CT):
                P[blk, :] = 0.0
                P[:, blk] = 0.0
        if not x["vision_keyframe_set"]:
            x["R_vk"] = x["R"].copy()
            x["p_vk"] = x["p"].copy()
            x["P_theta_vk"] = x["P"][_IDX_THETA, _IDX_THETA].copy()
            x["P_p_vk"] = x["P"][_IDX_P, _IDX_P].copy()
            # The stored pose is the current estimate, so its error starts at
            # zero with the covariance it is being stored under. The pose is a
            # raw copy, so this is the only place that fact can be recorded.
            x["c_p"] = np.zeros(3)
            x["c_t"] = np.zeros(3)
            P = x["P"]
            self._commit_anchor_covariance(P)
            x["vision_keyframe_set"] = True
            return True, 0.0, True

        if self.cfg.vision_model == "clone":
            return self._vision_update_clone(x, R_rel_meas, t_rel_meas, rot_sigma_deg, trans_sigma_m, t_s)

        R_prev, p_prev = x["R_vk"], x["p_vk"]
        R_cur = x["R"]

        # Rotation, expressed in the previous body frame. With the keyframe
        # already corrected, R_prev^T R_true = R_rel_pred Exp(dtheta), so
        #
        #   z_rot = Log(R_rel_meas R_rel_pred^T)
        #         = Log(R_rel_pred Exp(dtheta) R_rel_pred^T)
        #         = R_rel_pred dtheta
        #
        # using the conjugation identity Log(Q Exp(v) Q^T) == Q v, which holds
        # for any rotation Q. The residual is therefore R_rel_pred dtheta and
        # *not* dtheta: the Jacobian on the attitude block is R_rel_pred, and it
        # collapses to the identity only in the special case R_rel_pred == I.
        # Claiming H = I here is a frame error of exactly the kind the
        # translation block below documents, and it is invisible whenever the
        # inter-frame rotation is small.
        # (Pinned against a finite-difference Jacobian in
        # tests/test_estimators.py, which is what caught it.)
        # The anchor model carries ``c_t`` as an unknown body-frame
        # perturbation of the relative rotation, not as the stored anchor
        # attitude. At the consistent point
        #   R_rel_meas == R_rel_pred Exp(-c_t),
        # equivalently Exp(-c_t) == R_rel_pred^T R_rel_meas. It is a *state*, not
        # a term added to the innovation noise: adding it to R would let the
        # filter average it away, which is the self-confirmation failure this
        # state exists to prevent. The clone model below uses the same state name
        # for the stored pose's attitude error, which is a different convention;
        # the Jacobian here is the anchor one, and central differences of this
        # method's own residual pin it under the generative model above
        # (tests/test_estimators.py).
        # Known limitation: the translation half below has no ``c_t`` column, so
        # the ``[t]x c_t`` term the clone model carries is absent. It is not
        # added here: this is the declared control row (ADR-0036) and its
        # behaviour stays unchanged.
        R_rel_pred = R_prev.T @ R_cur
        Rcov_rot = np.eye(3) * np.deg2rad(rot_sigma_deg) ** 2
        H_rot = np.zeros((3, self._n))
        H_rot[:, _IDX_THETA] = R_rel_pred
        if self.cfg.vision_anchor_modelled:
            z_rot = rot_log(R_rel_meas @ rot_exp(x["c_t"]) @ R_rel_pred.T)
            # At the consistent point R_rel_meas == R_rel_pred Exp(-c_t) the
            # residual vanishes, and perturbing c_t gives
            #   z_rot = Log(R_rel_pred Exp(c_t + d) R_rel_pred^T)
            #         = R_rel_pred Log(Exp(c_t + d) Exp(-c_t))
            #         = R_rel_pred J_r(c_t) d,
            # because the perturbation enters on the *right* of Exp(c_t). The
            # right Jacobian is the transpose of the left one; using R_rel_pred
            # alone is exact only at c_t == 0 and misstates the derivative by
            # O(|c_t|/2) otherwise. Sign: H is the negative of this, in the same
            # previous body frame as the attitude block.
            H_rot[:, _IDX_CT] = -R_rel_pred @ rot_right_jacobian(x["c_t"])
        else:
            z_rot = rot_log(R_rel_meas @ R_rel_pred.T)
            Rcov_rot = Rcov_rot + x["P_theta_vk"]
        # The two halves are gated on separate channels, deliberately. They are
        # two independent measurements that happen to arrive together, and
        # sharing one channel would mean a single corrupted rotation block also
        # invalidated the translation block -- and would make
        # max_consecutive_rejections count *measurement blocks* rather than
        # visual frames, declaring a fault at 3 frames where 5 were configured.
        ok_rot, innov_rot = self._update(x, z_rot, H_rot, Rcov_rot, sensor="vision_rot", t_s=t_s)

        # Translation, in the previous body frame. The measurement model is
        #   h(x) = R_prev^T (p_cur - p_prev)
        # so the residual is z = t_meas - h(x_nom) and the Jacobian is
        # H = dh/dp = +R_prev^T. (Note that d(residual)/d(nominal p) is
        # -R_prev^T, which is *not* H: H is the derivative of the measurement
        # model. Using the residual derivative here pushes the state the wrong
        # way, which is why this distinction is written down.)
        # The anchor position carries an unknown constant error ``c_p``:
        #   t_rel = R_prev^T (p_cur - p_prev - c_p)
        # so the residual is z = t_meas - h(x_nom) and the Jacobian is
        # [0 R_prev^T 0 0 0 | 0 | -R_prev^T]. The anchor term is a state block
        # rather than an addition to the innovation covariance, for the same
        # reason as the attitude block above.
        # There is no ``c_t`` column here, so the ``[t]x c_t`` term that the
        # clone model carries is omitted. That is a known limitation of this
        # control-row measurement model, not an oversight to patch silently:
        # ADR-0036 keeps the row as the declared-broken control.
        H_trans = np.zeros((3, self._n))
        H_trans[:, _IDX_P] = R_prev.T
        Rcov_trans = np.eye(3) * trans_sigma_m**2
        if self.cfg.vision_anchor_modelled:
            z_trans = t_rel_meas - R_prev.T @ (x["p"] - p_prev - x["c_p"])
            H_trans[:, _IDX_CP] = -R_prev.T
        else:
            z_trans = t_rel_meas - R_prev.T @ (x["p"] - p_prev)
            Rcov_trans = Rcov_trans + R_prev.T @ x["P_p_vk"] @ R_prev
        ok_trans, innov_trans = self._update(x, z_trans, H_trans, Rcov_trans, sensor="vision_trans", t_s=t_s)

        # Re-commit the anchor only when the configured interval has elapsed.
        # With None the anchor stays where it was first set, so
        # every visual measurement is a genuine constraint against one fixed pose
        # rather than against a pose the filter just produced from its own output.
        x["vision_updates"] = int(x["vision_updates"]) + 1
        interval = self.cfg.vision_keyframe_interval
        if interval is not None and x["vision_updates"] % int(interval) == 0:
            x["R_vk"] = x["R"].copy()
            x["p_vk"] = x["p"].copy()
            x["c_p"] = np.zeros(3)
            x["c_t"] = np.zeros(3)
            P = x["P"]
            self._commit_anchor_covariance(P)
        return (ok_rot and ok_trans), innov_rot + innov_trans, ok_rot

    def _vision_update_clone(
        self,
        x: FilterState,
        R_rel_meas: np.ndarray,
        t_rel_meas: np.ndarray,
        rot_sigma_deg: float,
        trans_sigma_m: float,
        t_s: float,
    ) -> tuple[bool, float, bool]:
        """The relative-pose fix against a stochastic clone of the previous pose (blocker B1 spike).

        The clone is the stored pose ``(R_vk, p_vk)`` with six error states, ``c_t`` (attitude, right
        perturbation like the live attitude) and ``c_p`` (position, world frame). Writing the true previous pose
        as ``R_vk Exp(c_t)`` and ``p_vk + c_p``, and the live pose as ``R Exp(theta)`` and ``p + dp``:

            rotation:     z = Log(R_meas R_rel^T)  ~  R_rel theta - c_t,          R_rel = R_vk^T R
            translation:  z = t_meas - R_vk^T (p - p_vk)  ~  R_vk^T (dp - c_p) + [t_pred]x c_t

        so the Jacobians are ``[R_rel on theta, -I on c_t]`` and ``[R_vk^T on dp, -R_vk^T on c_p, [t_pred]x on
        c_t]``. The clone starts perfectly correlated with the live pose and the correlation is kept by the
        ordinary propagation (the clone rows of the transition are the identity), which is what the anchor model
        discards at every commit. After an update the corrections to the clone are injected into ``R_vk`` and
        ``p_vk``. Whether this closes B1 is the question; it is not assumed.

        With ``vision_gm_error`` on (ADR-0034) the measurement also carries the two Gauss-Markov states ``e_rot`` and
        ``e_trans``. The columns are derived from how the generator applies the noise
        (``sensors/models.py``, ``visual_updates``): it draws one noise vector per block, ``n = e + w`` with ``e`` the
        correlated part and ``w`` the white part, and sets

            R_meas = R_rel_true Exp(n_rot),        t_meas = t_rel_true + n_trans,

        the rotation noise on the right of the true relative rotation and the translation noise added in the previous
        frame, where ``t_rel_true`` is expressed. With the true previous pose ``R_vk Exp(c_t)`` and the true live pose
        ``R Exp(theta)``, ``R_rel_true = Exp(-c_t) R_rel Exp(theta)``. The filter predicts the measurement from its
        estimates ``e_hat`` as ``R_rel Exp(e_hat_rot)`` and ``t_pred + e_hat_trans``, so the residuals are

            rotation:     z = Log(R_meas (R_rel Exp(e_hat))^T)
                            = Log(Exp(-c_t) R_rel Exp(theta) Exp(e_hat + de + w) Exp(-e_hat) R_rel^T)
                            ~ R_rel theta - c_t + R_rel J_l(e_hat) (de + w)
            translation:  z = t_meas - t_pred - e_hat_trans
                            ~ R_vk^T (dp - c_p) + [t_pred]x c_t + de + w

        using ``Exp(e + d) Exp(-e) = Exp(J_l(e) d)`` with ``J_l(e) = J_r(-e)``. So the new columns are
        ``R_rel J_l(e_hat_rot)`` on ``e_rot`` and the identity on ``e_trans``. The first is ``R_rel`` and not the
        identity because the noise sits on the right of ``R_rel_true`` and the residual is read in the previous frame.
        The second is the identity and not ``R_vk^T`` because the translation noise is already in that frame. The
        factor ``J_l(e_hat)`` is the exact derivative at the linearisation point (it is the identity only at
        ``e_hat = 0``), the same care the anchor model takes with ``J_r(c_t)``. Both columns are pinned against finite
        differences of this method's own residual in ``tests/test_gm_visual_error.py``. The white part keeps the
        isotropic covariance ``(1 - rho)`` times the declared sigma squared, as the declared noise did, without the
        second-order ``R_rel J_l J_l^T R_rel^T`` factor, which differs from the identity by the square of ``|e_hat|``.
        """
        gm = self._gm
        R_prev, R_cur = x["R_vk"], x["R"]
        R_rel_pred = R_prev.T @ R_cur
        R_rel_hat = R_rel_pred @ rot_exp(x["e_rot"]) if gm else R_rel_pred  # the predicted measurement
        z_rot = rot_log(R_rel_meas @ R_rel_hat.T)
        H_rot = np.zeros((3, self._n))
        H_rot[:, _IDX_THETA] = R_rel_pred
        H_rot[:, _IDX_CT] = -np.eye(3)
        Rcov_rot = np.eye(3) * np.deg2rad(rot_sigma_deg) ** 2
        if gm:
            H_rot[:, _IDX_ER] = R_rel_pred @ rot_right_jacobian(-x["e_rot"])
            Rcov_rot = Rcov_rot * (1.0 - self.cfg.vision_gm_rho)
        scales = self._vision_scales
        if scales is None:
            ok_rot, innov_rot = self._update(x, z_rot, H_rot, Rcov_rot, sensor="vision_rot", t_s=t_s)
        else:
            d_rot = self._scale_statistic(x, z_rot, H_rot, Rcov_rot)
            ok_rot, innov_rot = self._update(x, z_rot, H_rot, scales[0].value * Rcov_rot, sensor="vision_rot", t_s=t_s)
            self._scale_after(scales[0], d_rot, t_s, ok_rot)

        # The rotation update may have corrected the live pose and the clone; the translation half is built from
        # the state as it now stands.
        R_prev, p_prev = x["R_vk"], x["p_vk"]
        t_pred = R_prev.T @ (x["p"] - p_prev)
        z_trans = t_rel_meas - t_pred
        H_trans = np.zeros((3, self._n))
        H_trans[:, _IDX_P] = R_prev.T
        H_trans[:, _IDX_CP] = -R_prev.T
        H_trans[:, _IDX_CT] = _skew(t_pred)
        Rcov_trans = np.eye(3) * trans_sigma_m**2
        if gm:
            z_trans = z_trans - x["e_trans"]
            H_trans[:, _IDX_ET] = np.eye(3)
            Rcov_trans = Rcov_trans * (1.0 - self.cfg.vision_gm_rho)
        if scales is None:
            ok_trans, innov_trans = self._update(x, z_trans, H_trans, Rcov_trans, sensor="vision_trans", t_s=t_s)
        else:
            # After the rotation update, from the state as it now stands, like the translation half itself.
            d_trans = self._scale_statistic(x, z_trans, H_trans, Rcov_trans)
            ok_trans, innov_trans = self._update(
                x, z_trans, H_trans, scales[1].value * Rcov_trans, sensor="vision_trans", t_s=t_s
            )
            self._scale_after(scales[1], d_trans, t_s, ok_trans)

        x["vision_updates"] = int(x["vision_updates"]) + 1
        interval = self.cfg.vision_keyframe_interval
        if interval is not None and x["vision_updates"] % int(interval) == 0:
            x["R_vk"] = x["R"].copy()
            x["p_vk"] = x["p"].copy()
            x["c_p"] = np.zeros(3)
            x["c_t"] = np.zeros(3)
            self._commit_anchor_covariance(x["P"])
        return (ok_rot and ok_trans), innov_rot + innov_trans, ok_rot

    @staticmethod
    def _scale_statistic(x: FilterState, y: np.ndarray, H: np.ndarray, R0: np.ndarray) -> float:
        """``d = y^T S0^-1 y / 3`` with ``S0 = H P H^T + R0`` and ``R0`` the base (unscaled) covariance (ADR-0031).

        ``NaN`` when ``S0`` cannot be inverted: the update is then skipped by :meth:`_scale_after` and a run never
        raises for it (ADR-0032).
        """
        S0 = H @ x["P"] @ H.T + R0
        try:
            return float(y @ np.linalg.solve(S0, y)) / 3.0
        except np.linalg.LinAlgError:
            return float("nan")

    @staticmethod
    def _scale_after(scale: VisualScale, d: float, t_s: float, accepted: bool) -> None:
        """Give one block's ``d`` to its scale after the update. Every visual update counts (ADR-0032).

        ``accepted`` is the gate's decision, as ``_update`` returned it. It is not a condition: a rejected update
        enters the mean like any other and is only counted (``n_rejected_used``), so the run statistics show how much
        of the adaptation came from updates the gate rejected. A ``d`` that is not finite, because the innovation
        covariance was not usable, is skipped and counted (``n_skipped_nonfinite``): the scale holds, its time is not
        recorded, and nothing is raised inside a run.
        """
        if not math.isfinite(d):
            scale.skip_nonfinite()
            return
        scale.update(d, t_s)
        if not accepted:
            scale.mark_rejected_used()

    # -- main loop -----------------------------------------------------------

    def run(
        self,
        imu: ImuSample,
        gnss: GnssFix | None = None,
        vision: VisionUpdate | None = None,
        t0: float | None = None,
        t_end: float | None = None,
        initial: InitialState | None = None,
    ) -> EstimatorResult:
        wall_start = time.perf_counter()
        if t0 is not None or t_end is not None:
            imu = imu.subset(t0=t0, t1=t_end)
        n = len(imu)
        if n < 2:
            raise ValueError("ESKF needs at least 2 IMU samples")

        # A run owns fresh diagnostics. Production callers build a new filter,
        # but reusing one instance must not append to the previous run's GNSS
        # logs or inherit its FDIR channels and fault history. The metadata below
        # gets copies as well, so a later run cannot mutate an earlier result.
        self.fdir.reset()
        self.fdir_inflations = 0
        self.gnss_innovations = []
        self.bias_log = []

        x = self._initial_state()
        cfg0 = self.cfg
        self._vision_scales = (
            (
                VisualScale(cfg0.vision_scale_tau_s, cfg0.vision_scale_min, cfg0.vision_scale_max),
                VisualScale(cfg0.vision_scale_tau_s, cfg0.vision_scale_min, cfg0.vision_scale_max),
            )
            if cfg0.vision_adaptive_scale
            else None
        )
        if initial is not None:
            x["R"], x["p"], x["v"] = initial.R.copy(), initial.p.copy(), initial.v.copy()
            x["b_a"], x["b_g"] = initial.b_a.copy(), initial.b_g.copy()
        cfg = self.cfg
        use_gnss = gnss is not None and cfg.gnss_enabled
        use_vision = vision is not None and cfg.vision_enabled
        # The `is not None` is spelled out rather than relying on `use_gnss`,
        # which is a plain bool and does not narrow the optional for a reader or
        # a type checker. Both halves of each condition are the same test.
        gnss_outages = gnss.outage_intervals() if use_gnss and gnss is not None else []
        g_fixes = gnss.valid() if use_gnss and gnss is not None else None
        v_updates = vision.valid() if use_vision and vision is not None else None
        g_ptr = 0
        v_ptr = 0

        poses = np.zeros((n, 4, 4))
        sigma_p = np.zeros(n)
        pos_cov = np.zeros((n, 3, 3))
        rot_cov = np.zeros((n, 3, 3))
        n_gnss_used = 0
        n_gnss_rejected = 0
        n_vision_used = 0
        n_vision_rejected = 0
        n_vision_init = 0
        gnss_seen = 0
        max_measurement_latency = 0.0
        anchor_snapshotted = False
        # Sums of the squared norm of the two Gauss-Markov estimates over the epochs of the run (ADR-0034). Only the
        # model reads them.
        gm_rot_sq = gm_trans_sq = 0.0
        gm_epochs = 0
        gg_sq = 0.0
        gg_epochs = 0
        integrity: list[IntegrityStatus] = []
        aiding = tuple(name for name, on in (("gnss", use_gnss), ("vision", use_vision)) if on)
        t_start = float(imu.t[0])
        last_accepted_gnss_s: float | None = None

        for k in range(n):
            t_k = float(imu.t[k])
            in_outage = any(start <= t_k <= end for start, end in gnss_outages)
            if in_outage and not anchor_snapshotted:
                # Snapshot the anchor at the start of the GNSS outage for cross-check
                x["anchor_snapshot"] = {
                    "R_vk": x["R_vk"].copy(),
                    "p_vk": x["p_vk"].copy(),
                    "c_p": x["c_p"].copy(),
                    "c_t": x["c_t"].copy(),
                    "P_p_vk": x["P_p_vk"].copy(),
                    "P_cp": x["P"][_IDX_CP, _IDX_CP].copy(),
                }
                anchor_snapshotted = True
            elif not in_outage:
                anchor_snapshotted = False
            if k > 0:
                dt = t_k - float(imu.t[k - 1])
                # Equal timestamps still need a pose, covariance and integrity record.
                if dt > 0.0:
                    self._propagate(x, imu.accel[k - 1], imu.gyro[k - 1], dt)

            if g_ptr is not None and g_fixes is not None:
                while g_ptr < len(g_fixes) and float(g_fixes.t[g_ptr]) <= t_k:
                    p_meas = g_fixes.positions[g_ptr]
                    latency = t_k - float(g_fixes.t[g_ptr])
                    max_measurement_latency = max(max_measurement_latency, latency)
                    gnss_seen += 1
                    own = g_fixes.cov[g_ptr] if cfg.gnss_per_fix_covariance and g_fixes.cov is not None else None
                    ok, _ = self._gnss_update(
                        x,
                        p_meas,
                        cfg.gnss_position_sigma_m,
                        t_s=t_k,
                        sigma_vertical=cfg.gnss_vertical_sigma_m,
                        variance=own,
                    )
                    n_gnss_used += int(ok)
                    if ok:
                        last_accepted_gnss_s = t_k
                    n_gnss_rejected += int(not ok)
                    g_ptr += 1

            if v_ptr is not None and v_updates is not None:
                while v_ptr < len(v_updates) and float(v_updates.t[v_ptr]) <= t_k:
                    had_keyframe = bool(x["vision_keyframe_set"])
                    ok, _, _ = self._vision_update(
                        x,
                        v_updates.R_rel[v_ptr],
                        v_updates.t_rel[v_ptr],
                        cfg.vision_rot_sigma_deg,
                        cfg.vision_trans_sigma_m,
                        t_s=t_k,
                    )
                    v_ptr += 1
                    if not had_keyframe:
                        # The first frame after a stream starts (or restarts)
                        # only establishes the reference keyframe; it carries no
                        # constraint, so it is counted separately rather than
                        # being passed off as a successful fusion.
                        n_vision_init += 1
                        continue
                    n_vision_used += int(ok)
                    n_vision_rejected += int(not ok)

            poses[k, :3, :3] = x["R"]
            poses[k, :3, 3] = x["p"]
            poses[k, 3, :3] = 0.0
            poses[k, 3, 3] = 1.0
            pos_cov[k] = x["P"][_IDX_P, _IDX_P]
            rot_cov[k] = x["P"][_IDX_THETA, _IDX_THETA]
            sigma_p[k] = float(np.sqrt(max(np.trace(x["P"][_IDX_P, _IDX_P]), 0.0) / 3.0))
            p_var = np.diag(x["P"][_IDX_P, _IDX_P])
            integrity.append(
                make_status(
                    t_k,
                    x["p"],
                    math.sqrt(max(float(p_var[0] + p_var[1]) / 2.0, 0.0)),
                    math.sqrt(max(float(p_var[2]), 0.0)),
                    self.fdir.nis,
                    t_k - (t_start if last_accepted_gnss_s is None else last_accepted_gnss_s),
                    aiding,
                )
            )
            if self._gm:
                gm_rot_sq += float(x["e_rot"] @ x["e_rot"])
                gm_trans_sq += float(x["e_trans"] @ x["e_trans"])
                gm_epochs += 1
            if self._gg:
                gg_sq += float(x["e_gnss"] @ x["e_gnss"])
                gg_epochs += 1

        traj = Trajectory(t=imu.t.copy(), poses=poses, name=self.name)
        elapsed = time.perf_counter() - wall_start
        stats = {
            "gnss_fixes_seen": float(gnss_seen),
            "gnss_updates_used": float(n_gnss_used),
            "gnss_updates_rejected": float(n_gnss_rejected),
            "vision_updates_used": float(n_vision_used),
            "vision_updates_rejected": float(n_vision_rejected),
            "vision_keyframe_initialisations": float(n_vision_init),
            "final_pos_sigma_m": sigma_p[-1],
            "max_pos_sigma_m": float(np.max(sigma_p)),
            "gyro_bias_final_rad_s": float(np.linalg.norm(x["b_g"])),
            "accel_bias_final_m_s2": float(np.linalg.norm(x["b_a"])),
            "max_measurement_latency_s": max_measurement_latency,
            "realtime_factor": traj.duration / elapsed if elapsed > 0 else float("inf"),
        }
        # FDIR counters are reported alongside the gate counters rather than
        # replacing them: "5 updates rejected" and "the GNSS channel was declared
        # faulty at t=4.2 s and recovered at t=9.0 s" are different facts, and a
        # downstream consumer needs both. The event list goes into the metadata
        # because a fault timeline is data, not a log line.
        stats.update(self.fdir.stats())
        stats["fdir_inflations"] = float(self.fdir_inflations)
        if self._vision_scales is not None:
            # Only with the scale on, so that every existing output is unchanged (ADR-0031).
            for label, sc in zip(("rot", "trans"), self._vision_scales, strict=True):
                stats[f"vision_scale_{label}_mean"] = float(sc.mean)
                stats[f"vision_scale_{label}_min"] = float(sc.min_seen)
                stats[f"vision_scale_{label}_max"] = float(sc.max_seen)
                stats[f"vision_scale_{label}_final"] = float(sc.value)
            stats["vision_scale_updates_used"] = float(self._vision_scales[0].n_used)
            stats["vision_scale_trans_updates_used"] = float(self._vision_scales[1].n_used)
            stats["vision_scale_rot_rejected_used"] = float(self._vision_scales[0].n_rejected_used)
            stats["vision_scale_trans_rejected_used"] = float(self._vision_scales[1].n_rejected_used)
            stats["vision_scale_skipped_nonfinite"] = float(
                self._vision_scales[0].n_skipped_nonfinite + self._vision_scales[1].n_skipped_nonfinite
            )
        if self._gm:
            # Only with the model on, so that every existing output is unchanged (ADR-0034). The state RMS is over the
            # epochs of the run, of the norm of the estimated error (rad for the rotation, m for the translation). The
            # final standard deviation is the square root of the mean diagonal of the final covariance block.
            stats["vision_gm_rot_state_rms"] = math.sqrt(gm_rot_sq / gm_epochs) if gm_epochs else 0.0
            stats["vision_gm_trans_state_rms"] = math.sqrt(gm_trans_sq / gm_epochs) if gm_epochs else 0.0
            stats["vision_gm_rot_std_final"] = float(np.sqrt(np.mean(np.diag(x["P"][_IDX_ER, _IDX_ER]))))
            stats["vision_gm_trans_std_final"] = float(np.sqrt(np.mean(np.diag(x["P"][_IDX_ET, _IDX_ET]))))
        if self._gg:
            stats["gnss_gm_state_rms"] = math.sqrt(gg_sq / gg_epochs) if gg_epochs else 0.0
            stats["gnss_gm_std_final"] = float(np.sqrt(np.mean(np.diag(x["P"][_IDX_EG, _IDX_EG]))))
        traj.metadata["sigma_p"] = sigma_p
        # The attitude block of the covariance, for scoring the attitude. In the metadata and not in the result type, so
        # that no existing output or signature changes.
        traj.metadata["rotation_cov"] = rot_cov
        traj.metadata["gnss_innovations"] = list(self.gnss_innovations)
        traj.metadata["bias_log"] = list(self.bias_log)
        traj.metadata["fdir_events"] = [e.as_dict() for e in self.fdir.events]
        # One record per epoch for downstream decision logic (ADR-0035). In the metadata, as the covariance is.
        traj.metadata["integrity"] = integrity
        return EstimatorResult(
            trajectory=traj,
            runtime_s=elapsed,
            stats=stats,
            name=self.name,
            position_cov=pos_cov,
        )
