"""Sunrise and sunset, to within a minute or two (the US Naval Observatory's almanac method). No downloads."""
import math
from datetime import date, datetime, timedelta, timezone

ZENITH = 90.833        # the sun's centre this far from straight up: the top edge just touching the horizon


def _event(d, lat, lon, rising):
    rad, deg = math.radians, math.degrees
    n = d.timetuple().tm_yday
    lng_hour = lon / 15
    t = n + ((6 if rising else 18) - lng_hour) / 24
    m = 0.9856 * t - 3.289
    l = (m + 1.916 * math.sin(rad(m)) + 0.020 * math.sin(rad(2 * m)) + 282.634) % 360
    ra = deg(math.atan(0.91764 * math.tan(rad(l)))) % 360
    ra = (ra + (l // 90) * 90 - (ra // 90) * 90) / 15
    sin_dec = 0.39782 * math.sin(rad(l))
    cos_dec = math.cos(math.asin(sin_dec))
    cos_h = (math.cos(rad(ZENITH)) - sin_dec * math.sin(rad(lat))) / (cos_dec * math.cos(rad(lat)))
    if not -1 <= cos_h <= 1:
        return None                                   # the sun doesn't rise (or set) that day
    h = (360 - deg(math.acos(cos_h)) if rising else deg(math.acos(cos_h))) / 15
    ut = (h + ra - 0.06571 * t - 6.622 - lng_hour) % 24
    at = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(hours=ut)
    # The answer is a time of day in UTC; put it on the day that's nearest local noon of d.
    noon = datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc) - timedelta(hours=lng_hour)
    while at - noon > timedelta(hours=12):
        at -= timedelta(days=1)
    while noon - at > timedelta(hours=12):
        at += timedelta(days=1)
    return at


def sunrise(d: date, lat, lon):
    return _event(d, lat, lon, True)


def sunset(d: date, lat, lon):
    return _event(d, lat, lon, False)
