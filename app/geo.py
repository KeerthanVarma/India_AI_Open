import math

_GEOHASH_ALPHABET = "0123456789bcdefghjkmnpqrstuvwxyz"


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_km = 6371.0088
    lat1, lat2 = math.radians(lat1), math.radians(lat2)
    delta_lat = lat2 - lat1
    delta_lon = math.radians(lon2 - lon1)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(min(1, math.sqrt(haversine)))


def eta_minutes(distance: float) -> int:
    return max(1, math.ceil(distance / 25 * 60))


def _geohash_from_cell(x: int, y: int, precision: int = 6) -> str:
    longitude_bits = (precision * 5 + 1) // 2
    latitude_bits = precision * 5 // 2
    value = 0
    for bit_index in range(precision * 5):
        if bit_index % 2 == 0:
            bit = (x >> (longitude_bits - 1 - bit_index // 2)) & 1
        else:
            bit = (y >> (latitude_bits - 1 - bit_index // 2)) & 1
        value = (value << 1) | bit
    return "".join(
        _GEOHASH_ALPHABET[(value >> shift) & 31]
        for shift in range((precision - 1) * 5, -1, -5)
    )


def geohash_encode(latitude: float, longitude: float, precision: int = 6) -> str:
    longitude_bits = (precision * 5 + 1) // 2
    latitude_bits = precision * 5 // 2
    x_count = 1 << longitude_bits
    y_count = 1 << latitude_bits
    x = min(x_count - 1, max(0, int((longitude + 180) / 360 * x_count)))
    y = min(y_count - 1, max(0, int((latitude + 90) / 180 * y_count)))
    return _geohash_from_cell(x, y, precision)


def geohash_cover(
    min_latitude: float,
    max_latitude: float,
    min_longitude: float,
    max_longitude: float,
    precision: int = 6,
) -> set[str]:
    longitude_bits = (precision * 5 + 1) // 2
    latitude_bits = precision * 5 // 2
    x_count = 1 << longitude_bits
    y_count = 1 << latitude_bits
    min_x = max(0, int((min_longitude + 180) / 360 * x_count))
    max_x = min(x_count - 1, int((max_longitude + 180) / 360 * x_count))
    min_y = max(0, int((min_latitude + 90) / 180 * y_count))
    max_y = min(y_count - 1, int((max_latitude + 90) / 180 * y_count))
    return {
        _geohash_from_cell(x, y, precision)
        for x in range(min_x, max_x + 1)
        for y in range(min_y, max_y + 1)
    }
