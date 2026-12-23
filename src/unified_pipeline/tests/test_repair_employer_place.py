"""A place written into an employer's name (`repair/employer_place.py`)."""
import pytest

from unified_pipeline.repair.employer_place import split_place


@pytest.mark.parametrize("value, cities, placed", [
    ("Example Institute, Springfield MA", (), ("Example Institute", "Springfield", "MA", "MA")),
    ("North Clinic, Emergency Department Bronx, New York", ["Bronx"],
     ("North Clinic, Emergency Department", "Bronx", "NY", "New York")),
    ("Example Hospital, White Plains, NY, USA", (), ("Example Hospital", "White Plains", "NY", "NY")),
])
def test_a_place_after_the_name_is_split_off(value, cities, placed):
    assert split_place(value, cities) == placed


@pytest.mark.parametrize("value", [
    "University of Washington", "Example Center, University of Washington",
    "Example College, Medical School, New York", "Oxford, UK", "Clinic, Western Michigan", "X"])
def test_a_name_that_only_contains_a_place_stays_whole(value):
    assert split_place(value) is None
