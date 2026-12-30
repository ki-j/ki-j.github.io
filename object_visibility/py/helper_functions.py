"""
helper_functions.py
======================

Vectorised night-visibility calculations built on astropy's full AltAz
pipeline (precession, nutation, aberration, UT1, polar motion, topocentric
parallax, optional refraction).

The night is sampled once on a single time grid (local mean noon -> next
local mean noon). Every quantity (Sun, Moon, all targets) is evaluated on that
grid in one vectorised transform each. Event times (sunset, twilight, sunrise,
transit) are then found by interpolating threshold crossings / maxima on the grid.
"""
import numpy as np
from astropy import units as u
from astropy.time import Time
from astropy.coordinates import AltAz, get_body
from astropy.coordinates.erfa_astrom import erfa_astrom, ErfaAstromInterpolator

R_EARTH = 6371000.0          # m
SUN_SEMIDIAMETER = 0.2667    # deg (mean, 16')
TWILIGHT = {'civil': -6.0, 'nautical': -12.0, 'astronomical': -18.0}  # altitude of the sun at each of the twilights


# ---------------------------------------------------------------- utilities

def standard_pressure(height):
    """barometric estimate of site pressure from elevation (isothermal, H ~ 8.4 km) [I just take this at face value]"""
    return 1013.25 * np.exp(-height.to_value(u.m) / 8400.0) * u.hPa


def horizon_dip(height, k=0.13):
    """dip of the sea horizon (deg), reduced by terrestrial refraction coefficient k [again, I just take at face value]"""
    h = max(height.to_value(u.m), 0.0)
    return np.degrees(np.sqrt(2.0 * h * (1.0 - k) / R_EARTH))


def horizon_refraction(pressure, temperature):
    """Refraction at the horizon (deg): standard 34' scaled to site P and T [did someone say, face value?]"""
    P = pressure.to_value(u.hPa)
    T = temperature.to_value(u.deg_C, equivalencies=u.temperature())
    return (34.0 / 60.0) * (P / 1010.0) * (283.0 / (273.15 + T))


def angular_sep_deg(alt1, az1, alt2, az2):
    """get the great-circle separation (deg) via the Vincenty formula (stable at all separations)"""
    a1, a2 = np.radians(alt1), np.radians(alt2)
    daz = np.radians(np.asarray(az2) - np.asarray(az1)) # change in azimuth
    toppety = np.hypot(np.cos(a2) * np.sin(daz),
                   np.cos(a1) * np.sin(a2) - np.sin(a1) * np.cos(a2) * np.cos(daz))
    bottomy = np.sin(a1) * np.sin(a2) + np.cos(a1) * np.cos(a2) * np.cos(daz)
    return np.degrees(np.arctan2(toppety, bottomy))


def hhmm(t):
    """Time -> 'HH:MM UTC' rounded to the nearest minute ('--:--' if the event doesn't occur)."""
    return '--:-- UTC' if t is None else f"{(t + 30 * u.s).strftime('%H:%M')} UTC"


def night_grid(location, evening_date, step=2 * u.min):
    """UTC times from local mean noon on `evening_date` to local mean noon the next day (aka, span the night)"""
    lon_h = location.lon.wrap_at(180 * u.deg).hour # longitude
    noon = Time(evening_date, scale='utc') + (12.0 - lon_h) * u.hour
    n = int(np.ceil((24 * u.hour / step).decompose().value)) + 1
    return noon + np.linspace(0.0, 24.0, n) * u.hour


# ------------------------------------------------------- grid event finding

def _crossings(x, y, threshold):
    """linearly interpolated x where y crosses threshold -> (rising, setting) arrays (aka, find x and y where y crosses a given threshold such as the twilights)"""
    diff = y - threshold
    below = diff < 0
    i = np.nonzero(below[:-1] != below[1:])[0]
    xc = x[i] + (x[i + 1] - x[i]) * diff[i] / (diff[i] - diff[i + 1])
    rising = diff[i + 1] >= 0
    return xc[rising], xc[~rising]


def _evening_morning(x, y, threshold):
    """first downward crossing and the first upward crossing after it (None if absent)."""
    rising, setting = _crossings(x, y, threshold)
    if setting.size == 0:
        return None, None
    eve = setting[0]
    later = rising[rising > eve]
    return eve, (later[0] if later.size else None)


def _parabolic_extremum(x, y, find_max=True):
    """Refine the grid extremum of y with a 3-point parabola -> (x_peak, y_peak) [honestly, I take this one as it comes]"""
    i = int(np.argmax(y) if find_max else np.argmin(y))
    i = min(max(i, 1), len(y) - 2)
    y0, y1, y2 = y[i - 1], y[i], y[i + 1]
    den = y0 - 2.0 * y1 + y2
    off = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    return x[i] + off * (x[1] - x[0]), y1 - 0.25 * (y0 - y2) * off


# ------------------------------------------------------------ main routine

def compute_night(location, evening_date, targets, *, step=2 * u.min,
                  pressure=None, temperature=10 * u.deg_C, humidity=0.3,
                  obswl=0.55 * u.micron, use_dip=True):
    
    """everything needed to plot one night, computed on a single shared time grid

    params
    ------
    location : EarthLocation object; location of observer
    evening_date : str; 'YYYY-MM-DD' of the evening on which the night starts
    targets : SkyCoord array (ICRS); targets given in input
    step : float; grid spacing (events are interpolated, so 2-5 min is plenty)
    pressure (optional) : float; site pressure. None -> estimated from elevation. Set 0 hPa to disable refraction.
    use_dip (optional) : include the dip of the sea horizon in the sunrise/sunset definition

    Returns
    -------
    dict with times, sun_alt, sunset, sunrise, twilight{civil,nautical,astronomical: (evening, morning)},
    midnight, moon_alt, moon_az, targets[list of dicts: alt, az, moon_sep, transit_time, transit_alt].
    Events that do not occur (polar day / no astronomical darkness) are None.
    """

    # define the night
    times = night_grid(location, evening_date, step)
    t0 = times[0]
    x = (times - t0).to_value(u.hour)
    to_time = lambda h: None if h is None else t0 + h * u.hour

    # calculate pressure from elevation if not given
    if pressure is None:
        pressure = standard_pressure(location.height)

    # calculate altaz coords in the sky with and without refraction
    geometric = AltAz(obstime=times, location=location)  # pressure = 0 -> no refraction
    observed = AltAz(obstime=times, location=location, pressure=pressure,
                     temperature=temperature, relative_humidity=humidity, obswl=obswl)

    # thank you claude for this next bit...
    # Interpolating the ERFA astrometry parameters gives a large speed-up for long
    # time arrays at negligible (micro-arcsecond-level) cost in accuracy.
    with erfa_astrom.set(ErfaAstromInterpolator(5 * u.min)):
        sun_alt = get_body('sun', times, location).transform_to(geometric).alt.deg
        moon_aa = get_body('moon', times, location).transform_to(observed) # altaz coords of moon over the night
        target_aa = [tgt.transform_to(observed) for tgt in targets] # altaz coords of target over the night

    # sunrise/sunset: upper limb on the horizon, refraction scaled to the site by height
    horizon = -(SUN_SEMIDIAMETER + horizon_refraction(pressure, temperature)
                + (horizon_dip(location.height) if use_dip else 0.0))
    sunset, sunrise = _evening_morning(x, sun_alt, horizon)
    twilight = {k: tuple(map(to_time, _evening_morning(x, sun_alt, a)))
                for k, a in TWILIGHT.items()}
    midnight, _ = _parabolic_extremum(x, sun_alt, find_max=False)

    # calculate transit time and altitude for a given target from the altaz coords
    moon_alt, moon_az = moon_aa.alt.deg, moon_aa.az.deg
    target_out = []
    for aa in target_aa:
        alt, az = aa.alt.deg, aa.az.deg
        _, transit = _crossings(x, np.sin(np.radians(az)), 0.0)
        if transit.size:
            transit_time = transit[np.argmin(np.abs(transit - midnight))]
            transit_alt = float(np.interp(transit_time, x, alt))
        else:
            transit_time, transit_alt = None, None
        target_out.append(dict(
            alt=alt, az=az,
            moon_sep=angular_sep_deg(alt, az, moon_alt, moon_az),
            transit_time=to_time(transit_time),
            transit_alt=transit_alt,
        ))

    return dict(times=times, sun_alt=sun_alt,
                sunset=to_time(sunset), sunrise=to_time(sunrise),
                twilight=twilight, midnight=to_time(midnight),
                moon_alt=moon_alt, moon_az=moon_az, targets=target_out)
