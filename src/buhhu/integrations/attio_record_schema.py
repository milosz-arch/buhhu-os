"""Check the observed CRM schema before enabling record synchronization.

Pure metadata inspection, never record I/O or business authorization.
"""

REQUIRED_FIELDS = {
    'companies': {'domains': ('domain', True, True), 'name': ('text', False, False)},
    'people': {'email_addresses': ('email-address', True, True),
               'name': ('personal-name', False, False),
               'company': ('record-reference', False, False)},
}


def inspect_record_schema(scopes, objects):
    """Return safe capability findings from selected provider metadata only.

    This does not prove actual record visibility, write success or identity
    matching. It cannot authorize a live mutation. Unknown required fields block
    create readiness until an explicit mapping exists.
    """
    problems = []
    if type(scopes) is not str or type(objects) is not dict:
        return {'ready': False, 'status': 'invalid_metadata', 'problems': []}
    granted = set(scopes.split())
    if not granted & {'object_configuration:read', 'object_configuration:read-write'}:
        problems.append('missing_object_configuration_read')
    if 'record_permission:read-write' not in granted:
        problems.append('missing_record_read_write')
    for obj, required in REQUIRED_FIELDS.items():
        fields = objects.get(obj)
        if type(fields) is not list or len(fields) > 1000:
            return {'ready': False, 'status': 'invalid_metadata', 'problems': []}
        indexed = {}
        for item in fields:
            if type(item) is not dict or type(item.get('api_slug')) is not str:
                return {'ready': False, 'status': 'invalid_metadata', 'problems': []}
            slug = item['api_slug']
            if not slug or len(slug) > 200 or slug in indexed:
                return {'ready': False, 'status': 'invalid_metadata', 'problems': []}
            flags = ('is_writable', 'is_unique', 'is_required', 'is_archived', 'is_multiselect')
            if type(item.get('type')) is not str or any(type(item.get(f)) is not bool for f in flags):
                return {'ready': False, 'status': 'invalid_metadata', 'problems': []}
            indexed[slug] = item
            if item['is_required'] and not item['is_archived'] and slug not in required:
                # Do not echo unknown provider-controlled field labels.
                if obj + ':unmapped_required_field' not in problems:
                    problems.append(obj + ':unmapped_required_field')
        for slug, (kind, unique, multi) in required.items():
            item = indexed.get(slug)
            prefix = obj + ':' + slug + ':'
            if item is None:
                problems.append(prefix + 'missing')
            elif (item['type'] != kind or not item['is_writable'] or item['is_archived']
                  or item['is_unique'] != unique or item['is_multiselect'] != multi):
                problems.append(prefix + 'incompatible')
    return {'ready': not problems,
            'status': 'record_schema_and_scope_verified' if not problems else 'record_sync_blocked',
            'problems': problems}
