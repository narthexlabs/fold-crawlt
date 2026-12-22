"""Local time zone per see (copied from narthexlabs/fold-app scripts/us/build_us_static.py; keep the two alike).

Calendar feeds are stored in the parish's own local time: ingest/us/sites/run_state.py sets the feed readers' zone
(ingest/connectors/calendars/adapters.TZ) from here before it reads a diocese's calendars."""
import re

TZ_STATE = {
    "AL": "America/Chicago", "AK": "America/Anchorage", "AZ": "America/Phoenix", "AR": "America/Chicago", "CA": "America/Los_Angeles",
    "CO": "America/Denver", "CT": "America/New_York", "DE": "America/New_York", "DC": "America/New_York", "FL": "America/New_York",
    "GA": "America/New_York", "HI": "Pacific/Honolulu", "ID": "America/Boise", "IL": "America/Chicago", "IN": "America/Indiana/Indianapolis",
    "IA": "America/Chicago", "KS": "America/Chicago", "KY": "America/New_York", "LA": "America/Chicago", "ME": "America/New_York",
    "MD": "America/New_York", "MA": "America/New_York", "MI": "America/Detroit", "MN": "America/Chicago", "MS": "America/Chicago",
    "MO": "America/Chicago", "MT": "America/Denver", "NE": "America/Chicago", "NV": "America/Los_Angeles", "NH": "America/New_York",
    "NJ": "America/New_York", "NM": "America/Denver", "NY": "America/New_York", "NC": "America/New_York", "ND": "America/Chicago",
    "OH": "America/New_York", "OK": "America/Chicago", "OR": "America/Los_Angeles", "PA": "America/New_York", "RI": "America/New_York",
    "SC": "America/New_York", "SD": "America/Chicago", "TN": "America/Chicago", "TX": "America/Chicago", "UT": "America/Denver",
    "VT": "America/New_York", "VA": "America/New_York", "WA": "America/Los_Angeles", "WV": "America/New_York", "WI": "America/Chicago",
    "WY": "America/Denver", "VI": "America/St_Thomas", "PR": "America/Puerto_Rico",
}
TZ_SEE = {"el-paso": "America/Denver", "pensacola-tallahassee": "America/Chicago", "owensboro": "America/Chicago",
          "gary": "America/Chicago", "evansville": "America/Chicago", "rapid-city": "America/Denver", "knoxville": "America/New_York",
          "gallup": "America/Denver", "las-vegas": "America/Los_Angeles", "reno": "America/Los_Angeles"}


def zone(slug: str, see_state: str | None) -> str:
    short = re.sub(r"^(?:arch)?diocese-of-(?:the-)?", "", slug)
    return TZ_SEE.get(short) or TZ_STATE.get(see_state or "", "America/New_York")
