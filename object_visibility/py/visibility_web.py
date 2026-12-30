"""
visibility_web.py
=================

Browser (Pyodide) entry point for the object-visibility tool.
The web page calls  run(params_json) -> json  and gets back a base64 PNG
plus a table of events. The astronomy itself is done by helper_functions.
"""
import base64
import io
import json
import warnings

import numpy as np
import matplotlib
matplotlib.use('Agg')                       # no display in the browser: render to PNG
import matplotlib.dates as mdates
from matplotlib import pyplot as plt
from astropy import units as u
from astropy.time import Time
from astropy.coordinates import SkyCoord, EarthLocation, Angle, get_body
from astropy.utils import iers
from astropy.utils.data import conf as data_conf
from astropy.utils.exceptions import AstropyWarning

from helper_functions import compute_night, hhmm

# No network access from inside Pyodide: use the IERS tables bundled with
# astropy-iers-data and never try to refresh them.
#  - auto_max_age = None: accept bundled predictions even when they're >30 days old
#    (otherwise IERS_Auto raises "...set conf.auto_max_age = None" for dates past the
#    last measured value). UT1-UTC prediction error over months is ~tens of ms.
#  - iers_degraded_accuracy = 'warn': only warn for dates beyond the end of the table
#    (|UT1-UTC| < 0.9 s, i.e. < 0.004 deg in hour angle).
iers.conf.auto_download = False
iers.conf.auto_max_age = None
iers.conf.iers_degraded_accuracy = 'warn'
data_conf.allow_internet = False
warnings.simplefilter('ignore', AstropyWarning)

MAX_TARGETS = 12
TELESCOPES = {
    'none': dict(name='none', lower_shutter=None, lower_limit=None, dead_zone=None),
    'INT':  dict(name='INT (2.5 m)', lower_shutter=33, lower_limit=20, dead_zone=None),
    'TNG':  dict(name='TNG (3.58 m)', lower_shutter=None, lower_limit=14, dead_zone=89),
    'UBO':  dict(name='UBO (0.40 m)', lower_shutter=None, lower_limit=14, dead_zone=None),
}
COLOURS = ['#005F73', '#0A9396', '#94D2BD', '#E9D8A6', '#EE9B00', '#CA6702', '#BB3E03', '#AE2012']
BACK = '#000510'


def _dt(t):
    """astropy Time -> UTC datetime(s) for matplotlib (see the axvline/time_support issue)"""
    return t.utc.to_datetime()


def read_targets(text):
    """read the inputs in the form 'name, RA, Dec'. RA sexagesimal (hours) or decimal degrees; dec in degrees
    
    params
    ------
    text : str; input text from webpage. may contain multiple lines in the form name, ra, dec\n name, ra, dec etc...

    output
    ------
    names : str; list of names of the targets from the input
    coords : Skycoord object; ra and dec of the targets
    """
    names, ras, decs = [], [], []
    for n, line in enumerate(text.splitlines(), 1): # for each target...
        line = line.split('#')[0].strip() # remove any whitespace around the edges of the string
        if not line:
            continue
        parts = [p.strip() for p in line.split(',')] # separate into name, ra, dec (split by commas)
        if len(parts) != 3:
            raise ValueError(f"Target line {n}: expected 'name, RA, Dec', got '{line}'")
        name, ra, dec = parts
        sexagesimal = any(c in ra for c in ':hms ') # read in the sexagedecimal (e.g. XXhXXmXXs or XX:XX:XX)
        try: # convert from sexagidesimal to angles in degrees
            ras.append(Angle(ra, unit=u.hourangle if sexagesimal else u.deg).deg)
            decs.append(Angle(dec, unit=u.deg).deg)
        except Exception as exc:
            raise ValueError(f"Target line {n} ('{name}'): could not read RA/Dec ({exc})")
        names.append(name)
    if not names:
        raise ValueError("Enter at least one target.")
    # don't use more than 12 targets to avoid cluttering the plot
    if len(names) > MAX_TARGETS:
        raise ValueError(f"At most {MAX_TARGETS} targets per plot.")
    return names, SkyCoord(ra=ras * u.deg, dec=decs * u.deg, frame='icrs')


def default_evening(location, now):
    """set the default time to now, i.e. tonight if it's the afternoon, or last night if it's the morning
    
    params
    ------
    location : EarthLocation object; gives the location of the observer
    now : Time object; specifically Time.now()

    output
    ------
    default_evening : Time object; returned as year-month-day
    """
    local = now + location.lon.wrap_at(180 * u.deg).hour * u.hour # 'wrap' between -180 and 180 degrees (west, east)
    return (local - 12 * u.hour).strftime('%Y-%m-%d') # return as year-month-day


def make_plot(res, names, location, evening, tel, now=None):
    """create the visibility plot from the inputs above

    params
    ------
    res : dict; contains times, sunrise/set, twilights, moon loc etc (aka. all the results of the compute_night function)
    names : list; target names
    location : EarthLocation object; location of observer
    evening : Time object; evening either from input or default Time.now()
    tel : dict; information about the telescope (location, limits, mirror diameter etc)
    now (= None) : NoneType; this is basically a vertical line showing the current time if you choose to plot the current time and date

    output
    ------
    fig : matplotlib figure; the altitude plot
    """
    sunset, sunrise, tw = res['sunset'], res['sunrise'], res['twilight']
    fig, ax = plt.subplots(figsize=(14, 8), dpi=110)
    text_y = 65
    xlim = [sunset - 0.75 * u.hour, sunrise + 0.75 * u.hour]
    show_now = now is not None and xlim[0] < now < xlim[1] # show the now line if 'now' set to true and the plot actually spans the timeframe in the plot

    def vline_label(t, label, colour, left, **kw): # for any of the vertical lines, plot it and annotate
        ax.annotate(f'{label}: {hhmm(t)}', (_dt(t + (-10 if left else 10) * u.min), text_y),
                    color=colour, rotation=90, fontsize=8, fontweight='bold', **kw)

    # plot the sunrise and sunset times as vertical lines and annotate
    for t, lbl, left in [(sunset, 'Sunset', False), (sunrise, 'Sunrise', True)]:
        ax.axvline(_dt(t), color='red', linestyle='dashed', alpha=0.75)
        vline_label(t, lbl, 'red', left)
    # colour the background darker (do this for each progressive twilight phase)
    ax.axvspan(_dt(sunset), _dt(sunrise), color=BACK, alpha=0.4)

    # do the same as above but for the twilights
    twilights = {'civil': ('k', 1.0), 'nautical': ('#909090', 1.0), 'astronomical': ('white', 0.7)}
    for key, (colour, a) in twilights.items():
        eve, morn = tw[key]
        if eve is None or morn is None:
            continue
        ax.axvspan(_dt(eve), _dt(morn), color=BACK, alpha=0.5)
        vline_label(eve, key.capitalize(), colour, False, alpha=a)
        vline_label(morn, key.capitalize(), colour, True, alpha=a)

    # plot the times, create labels, and plot the moon
    times = res['times']
    times_dt = _dt(times) # convert to datetime
    in_view = (times > xlim[0]) & (times < xlim[1]) 
    label_idx = np.nonzero(in_view)[0][::max(1, in_view.sum() // 15)] # create labels based for times within range
    for i, (name, tgt) in enumerate(zip(names, res['targets'])):
        c = COLOURS[-(i + 1) % len(COLOURS)]
        ax.plot(times_dt, tgt['alt'], alpha=0.75, color=c, label=name)
        for j in label_idx:
            if 0 < tgt['alt'][j] < 90: # if the target is visible, annotate the moon separation values onto it
                ax.annotate(f"{tgt['moon_sep'][j]:.0f}", (times_dt[j], tgt['alt'][j]), fontsize=9, color=c)
    ax.plot(times_dt, res['moon_alt'], color='grey', linestyle='dashed', alpha=0.75, label='Moon')

    # plot the current time as a horizontal line
    if show_now:
        ax.axvline(_dt(now), color='cyan', linestyle='dashed')
        ax.annotate(f'Now: {hhmm(now)}', (_dt(now - 17 * u.min), text_y), color='cyan',
                    rotation=90, fontsize=8, fontweight='bold')

    # plot telescope limits
    lab_x = (tw['astronomical'][1] or sunrise) + 6 * u.min
    for lo, hi, lbl, dy in [(0, tel['lower_shutter'], 'Lower shutter limit', -1.5),
                            (0, tel['lower_limit'], 'Lower telescope limit', -1.5),
                            (tel['dead_zone'], 90, 'Dead zone', -0.5)]:
        if lo is None or hi is None:
            continue
        ax.axhspan(lo, hi, color='k', alpha=0.3)
        ax.annotate(lbl, (_dt(lab_x), (hi if lo == 0 else lo) + dy), color='orange',
                    fontsize=8, fontweight='bold')

    # axis labels, limits, and title
    ax.xaxis.set_major_locator(mdates.HourLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%H'))
    ax.set_xlim(_dt(xlim[0]), _dt(xlim[1]))
    ax.set_ylim(0, 90)
    ax.set_xlabel('Time (UTC)', fontsize=12)
    ax.set_ylabel('Altitude (degrees)', fontsize=12)
    ax.set_title(f'Night of {evening} | lat={location.lat.deg:.3f} lon={location.lon.deg:.3f} '
                 f'elev={location.height.to_value(u.m):.0f} m | telescope = {tel["name"]}', fontsize=12)
    ax.legend(loc='upper right', fontsize=9)
    fig.tight_layout()
    return fig


def _summary(res, names, tel, step_h):
    """create a table under the plot with information on each of the targets
    
    params
    ------
    res : dict; contains times, sunrise/set, twilights, moon loc etc (aka. all the results of the compute_night function)
    names : list; target names
    tel : dict; information about the telescope (location, limits, mirror diameter etc)
    step_h : astropy.time object; time step to assess over (e.g. 2 mins = 2 * u.min)
    """
    tw = res['twilight']['astronomical']
    times = res['times']
    if tw[0] is not None and tw[1] is not None:
        dark = (times >= tw[0]) & (times <= tw[1])
    else:  # no astronomical darkness: fall back to sunset-sunrise
        dark = (times >= res['sunset']) & (times <= res['sunrise'])
    limit = tel['lower_limit'] if tel['lower_limit'] is not None else 0.0
    rows = []
    for name, tgt in zip(names, res['targets']):
        ok = dark & (tgt['alt'] > limit)
        if tel['dead_zone'] is not None:
            ok &= tgt['alt'] < tel['dead_zone']
        rows.append(dict(
            name=name,
            transit=hhmm(tgt['transit_time']) if tgt['transit_time'] is not None else '--',
            transit_alt=None if tgt['transit_alt'] is None else round(tgt['transit_alt'], 1),
            hours_observable=round(float(ok.sum() * step_h), 1),
            min_moon_sep=None if not dark.any() else round(float(tgt['moon_sep'][dark].min()), 0),
        ))
    return rows


def _num(p, key, lo, hi, label):
    """assert a value in the dictionary 'p' is a number within set limits"""
    try:
        value = float(p[key])
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{label} must be a number.")
    if not lo <= value <= hi:
        raise ValueError(f"{label} must be between {lo} and {hi}.")
    return value


def run(params_json):
    p = json.loads(params_json)

    # East-positive longitude (west is negative), as astropy's EarthLocation expects.
    location = EarthLocation(lat=_num(p, 'lat', -90, 90, 'Latitude') * u.deg,
                             lon=_num(p, 'lon', -180, 360, 'Longitude') * u.deg,
                             height=_num(p, 'elev', -500, 6000, 'Elevation') * u.m)
    if p.get('date'):
        try:
            Time(p['date'], format='iso', scale='utc')
        except ValueError:
            raise ValueError("Date must be YYYY-MM-DD.")
    names, targets = read_targets(p['targets'])
    tel = TELESCOPES.get(p.get('telescope', 'none'), TELESCOPES['none'])
    now = Time.now()
    evening = p.get('date') or default_evening(location, now)

    kw = {}
    if p.get('pressure') not in (None, ''):
        kw['pressure'] = float(p['pressure']) * u.hPa
    if p.get('temperature') not in (None, ''):
        kw['temperature'] = float(p['temperature']) * u.deg_C
    step = 2 * u.min
    res = compute_night(location, evening, targets, step=step, **kw)
    if res['sunset'] is None or res['sunrise'] is None:
        raise ValueError("The Sun does not set and rise on this night at this site.")

    fig = make_plot(res, names, location, evening, tel, now=now)
    buf = io.BytesIO()
    fig.savefig(buf, format='png')
    plt.close(fig)

    # Approximate Moon illumination at local midnight from the Sun-Moon elongation.
    tmid = res['midnight']
    elong = get_body('sun', tmid).separation(get_body('moon', tmid)).rad
    illum = (1 - np.cos(elong)) / 2

    tw = res['twilight']
    events = {
        'Sunset': hhmm(res['sunset']),
        'Civil twilight starts': hhmm(tw['civil'][0]),
        'Nautical twilight starts': hhmm(tw['nautical'][0]),
        'Astronomical twilight starts': hhmm(tw['astronomical'][0]),
        'Astronomical twilight ends': hhmm(tw['astronomical'][1]),
        'Nautical twilight ends': hhmm(tw['nautical'][1]),
        'Civil twilight ends': hhmm(tw['civil'][1]),
        'Sunrise': hhmm(res['sunrise']),
        'Moon illumination (approx.)': f'{100 * illum:.0f}%',
    }
    return json.dumps(dict(
        evening=evening,
        png=base64.b64encode(buf.getvalue()).decode('ascii'),
        events=events,
        targets=_summary(res, names, tel, step.to_value(u.hour)),
    ))
