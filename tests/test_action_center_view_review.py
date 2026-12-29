"""Independent review tests, beyond the generated renderer's supplied suite."""

import copy
from html.parser import HTMLParser

import pytest

from buhhu.bd.action_center_view import SnapshotValidationError, render_action_center
from test_action_center_view import _make_valid_snapshot


@pytest.mark.parametrize('field', ['mode', 'schema_version'])
@pytest.mark.parametrize('value', [[], {}, None, True])
def test_wrong_root_field_types_raise_safe_contract_errors(field, value):
    snapshot = _make_valid_snapshot()
    snapshot[field] = value
    with pytest.raises(SnapshotValidationError):
        render_action_center(snapshot)


@pytest.mark.parametrize('field', ['category', 'state'])
@pytest.mark.parametrize('value', [[], {}, None, True])
def test_wrong_enum_types_never_leak_unhashable_exceptions(field, value):
    snapshot = _make_valid_snapshot()
    snapshot['items'][0][field] = value
    with pytest.raises(SnapshotValidationError):
        render_action_center(snapshot)


@pytest.mark.parametrize('field', ['task_id', 'message_id', 'digest'])
def test_trailing_newline_cannot_bypass_id_validation(field):
    snapshot = _make_valid_snapshot()
    obj = snapshot['items'][0] if field == 'task_id' else snapshot['items'][0]['message']
    obj[field] += '\n'
    with pytest.raises(SnapshotValidationError):
        render_action_center(snapshot)


def test_timestamp_control_character_is_rejected_even_when_iso_parser_accepts_it():
    snapshot = _make_valid_snapshot()
    snapshot['generated_at'] = '2026-10-28\n16:00:00+00:00'
    with pytest.raises(SnapshotValidationError):
        render_action_center(snapshot)


@pytest.mark.parametrize('state', ['needs_review', 'blocked', 'waiting'])
@pytest.mark.parametrize('category', ['message_review', 'reply_review', 'dispatch_exception', 'research_review'])
def test_all_supported_categories_and_states_render_without_invented_controls(category, state):
    snapshot = _make_valid_snapshot()
    snapshot['items'][0].update(category=category, state=state,
                               block_reason='Example block' if state == 'blocked' else None)
    assert '<article' in render_action_center(snapshot)


@pytest.mark.parametrize('field,limit', [('company_name', 500), ('reason', 4000), ('body', 20000),
                                       ('reference', 2000), ('note', 2000)])
def test_string_bounds_exactly_and_one_beyond(field, limit):
    snapshot = _make_valid_snapshot()
    item = snapshot['items'][0]
    obj = item['message'] if field == 'body' else item['sources'][0] if field in ('reference', 'note') else item
    obj[field] = 'a' * limit
    render_action_center(snapshot)
    obj[field] += 'a'
    with pytest.raises(SnapshotValidationError):
        render_action_center(snapshot)


def test_item_and_source_count_bounds():
    snapshot = _make_valid_snapshot()
    template = snapshot['items'][0]
    snapshot['items'] = []
    for n in range(100):
        item = copy.deepcopy(template)
        item['task_id'] = f'{n:08x}-0000-4000-8000-000000000000'
        snapshot['items'].append(item)
    render_action_center(snapshot)
    snapshot['items'].append(copy.deepcopy(template))
    with pytest.raises(SnapshotValidationError):
        render_action_center(snapshot)
    snapshot = _make_valid_snapshot()
    item = snapshot['items'][0]
    item['sources'] *= 20
    render_action_center(snapshot)
    item['sources'].append(copy.deepcopy(item['sources'][0]))
    with pytest.raises(SnapshotValidationError):
        render_action_center(snapshot)


class Elements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.attributes = []
    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend(attrs)


def test_hostile_content_stays_text_in_every_displayed_field():
    snapshot = _make_valid_snapshot()
    item = snapshot['items'][0]
    hostile = '</style><script>run()</script><img src=x onerror=run()>&"'
    for field in ('company_name', 'company_domain', 'contact_name', 'reason'):
        item[field] = hostile
    for field in ('sender', 'recipient', 'subject', 'body'):
        item['message'][field] = hostile
    item['sources'] = [{'reference': 'javascript:run()', 'note': hostile}]
    item.update(state='blocked', block_reason=hostile)
    parser = Elements()
    parser.feed(render_action_center(snapshot))
    assert not set(parser.tags) & {'script', 'img', 'iframe', 'input', 'button', 'form', 'a', 'link', 'svg'}
    assert not any(name.startswith('on') or name in ('href', 'src') for name, _ in parser.attributes)


def test_grouping_preserves_input_order_and_multiline_body():
    snapshot = _make_valid_snapshot()
    first = snapshot['items'][0]
    first['message']['body'] = 'Line one\n\n  indented line two'
    blocked = copy.deepcopy(first)
    blocked.update(task_id='00000000-0000-4000-8000-000000000003', state='blocked', block_reason='BLOCKED_MARKER')
    second = copy.deepcopy(first)
    second.update(task_id='00000000-0000-4000-8000-000000000004', company_name='SECOND_MARKER')
    snapshot['items'] = [blocked, first, second]
    document = render_action_center(snapshot)
    assert document.index('Example Engineering') < document.index('SECOND_MARKER') < document.index('BLOCKED_MARKER')
    assert 'Line one\n\n  indented line two' in document
