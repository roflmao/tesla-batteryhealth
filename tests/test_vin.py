import pytest

from app import vin


@pytest.mark.parametrize("number, expected", [
    ("5YJSA1E26HF000000", {"model": "Model S", "year": 2017, "plant": "Fremont, CA, USA"}),
    ("5YJXCBE20LF000000", {"model": "Model X", "year": 2020, "plant": "Fremont, CA, USA"}),
    ("7SAXCBE59PF000000", {"model": "Model X", "year": 2023, "plant": "Fremont, CA, USA"}),
    ("5YJSA7E5XRF000000", {"model": "Model S", "year": 2024, "plant": "Fremont, CA, USA"}),
    ("LRWYGDEE1TC000000", {"model": "Model Y", "year": 2026, "plant": "Shanghai, China"}),
    ("5YJ3E1EA5KF000000", {"model": "Model 3", "year": 2019, "plant": "Fremont, CA, USA"}),
])
def test_decode(number, expected):
    assert vin.decode(number) == expected


def test_decode_rejects_wrong_length():
    assert vin.decode("5YJS") == {}
