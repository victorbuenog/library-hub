"""Synthetic source-derived Vega rows, not live account fixtures."""
import pytest

from hub.media import media_category
from hub.vega import normalize_snapshot


@pytest.mark.parametrize('code,description,category', [
    ('j', 'Music CD', 'audio'),
    ('cbb', "Children's Board Book", 'books'),
    ('a', 'On Order Book', 'books'),
    ('k', 'Kit', 'other'),
])
def test_explicit_material_description_survives_other_group(code, description, category):
    # These observed catalog material mappings all have formatGroup=Other.
    # Classify from explicit material metadata, never from the borrowed title.
    material = {'code':code, 'description':description, 'workType':'Other', 'formatGroup':'Other'}
    row = {'id':'synthetic-transaction', 'vendor':'gates',
           'resource':{'id':'synthetic-resource', 'type':'instance',
                       'title':'Synthetic book, CD and movie words do not classify this item',
                       'materialType':code},
           'checkOutDate':'2028-02-01', 'dueDate':'2028-02-29'}
    snapshot = normalize_snapshot([row], [], [material], [{'code':'main', 'name':'Synthetic branch'}])
    assert len(snapshot.items) == 1
    assert snapshot.items[0].format == description
    assert media_category(snapshot.items[0].format) == category
