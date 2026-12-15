"""Classify one reference site into a runtime def-use kind (LESSONS row 8).

kinds: forward- the reference only passes the symbol unchanged as an argument / keyword value / field value (no call, no computation); not a runtime edge
       call   - calls / instantiates / passes a function, method, macro or class the other unit adds
       value  - reads a module-level value, constant, variable (also a class or enum used as a runtime object: extends, namespace)
       type   - type annotation, type alias, interface / struct type use, `typeof x` in a type position
       field  - reads / writes a field or option key
       import - the reference sits on an import line (never a runtime edge)
Input: the tree-sitter root of the referencing file, the SCIP/identifier range and the kind of the DEFINITION that is referenced
(tsdefs kind: function, method, class, struct, trait, const, field, enum, interface, type, macro, mod, or None)."""

RUNTIME = ('call', 'value')

MEMBER_LAST = {'member_expression': 'property', 'attribute': 'attribute', 'selector_expression': 'field', 'field_expression': 'field',
               'scoped_identifier': 'name', 'scoped_type_identifier': 'name', 'qualified_type': 'name', 'nested_identifier': None,
               'nested_type_identifier': 'name', 'member_expression_': None}
CALLEE_FIELDS = ('function', 'constructor', 'macro', 'type', 'name')
CALL_NODES = {'call_expression', 'call', 'new_expression', 'macro_invocation', 'composite_literal', 'struct_expression'}
# ancestors that put the reference in a type position
TYPE_ANC = {'type_annotation', 'type_arguments', 'type_parameters', 'type_alias_declaration', 'generic_type', 'type_query', 'extends_type_clause',
            'implements_clause', 'type_predicate', 'union_type', 'intersection_type', 'array_type', 'function_type', 'object_type', 'index_type_query',
            'type', 'reference_type', 'trait_bounds', 'qualified_type', 'pointer_type', 'slice_type', 'map_type', 'channel_type', 'type_constraint',
            'type_spec', 'type_identifier', 'predefined_type', 'literal_type', 'conditional_type', 'tuple_type', 'lookup_type', 'array_type',
            'dynamic_type', 'abstract_type', 'bounded_type', 'associated_type', 'where_predicate', 'type_cast_expression_', 'as_expression_'}
BOUNDARY_SUFFIX = ('_statement', '_declaration', '_item', '_definition', '_clause_')
BOUNDARY = {'statement_block', 'block', 'body', 'class_body', 'arguments', 'argument_list', 'formal_parameters', 'parameters', 'program', 'source_file',
            'module', 'declaration_list', 'field_declaration_list', 'object', 'array', 'arrow_function', 'function_expression', 'lambda', 'closure_expression'}
PROP_LEAVES = {'property_identifier', 'field_identifier', 'shorthand_property_identifier', 'shorthand_property_identifier_pattern', 'private_property_identifier'}


def _eq(a, b):
    return a is not None and b is not None and a.start_byte == b.start_byte and a.end_byte == b.end_byte and a.type == b.type


SHORTHAND = {'shorthand_property_identifier', 'shorthand_field_initializer'}


def _forwarded(c):
    """the reference expression c is handed over as is: an argument, a keyword argument (name or value), a key: value / struct field value, or a shorthand field"""
    if c.type in SHORTHAND: return True
    p = c.parent
    if p is None: return False
    t = p.type
    if t in ('arguments', 'argument_list'): return not (p.parent is not None and p.parent.type in ('class_definition', 'class_declaration'))      # class bases are runtime reads
    if t == 'keyword_argument': return True
    if t == 'pair': return _eq(p.child_by_field_name('value'), c)
    if t == 'field_initializer': return _eq(p.child_by_field_name('value'), c)
    if t == 'shorthand_field_initializer': return True
    if t == 'literal_element':
        g = p.parent
        if g is not None and g.type == 'keyed_element': return g.children[-1] is p or _eq(g.children[-1], p)
        return g is not None and g.type == 'literal_value'
    return False


def classify(root, sl, sc, el, ec, symkind, on_import=False):
    if on_import: return 'import'
    try:
        n = root.descendant_for_point_range((sl, sc), (el, ec))
    except Exception:
        n = None
    if n is None: return 'value'
    # climb to the whole reference expression (a.b.c, Foo::bar, f::<T>)
    c = n
    for _ in range(8):
        p = c.parent
        if p is None: break
        f = MEMBER_LAST.get(p.type)
        if f and _eq(p.child_by_field_name(f), c): c = p; continue
        if p.type == 'generic_function' and _eq(p.child_by_field_name('function'), c): c = p; continue
        if p.type in ('parenthesized_expression', 'non_null_expression') : c = p; continue
        break
    p = c.parent
    callee = False
    if p is not None:
        if p.type in CALL_NODES:
            callee = any(_eq(p.child_by_field_name(f), c) for f in CALLEE_FIELDS)
        elif p.type == 'decorator':
            callee = True
    if callee: return 'call'
    # type position
    if n.type in ('type_identifier', 'predefined_type'): return 'type'
    a, hops = n.parent, 0
    while a is not None and hops < 12:
        if a.type in TYPE_ANC: return 'type'
        if a.type in BOUNDARY or a.type.endswith(BOUNDARY_SUFFIX[:4]): break
        a = a.parent; hops += 1
    if symkind != 'field' or c.parent is not None and c.parent.type in ('arguments', 'argument_list', 'keyword_argument'):
        if _forwarded(c): return 'forward'
    # class bases are runtime reads
    if symkind == 'field': return 'field'
    if n.type in PROP_LEAVES and symkind not in ('function', 'method', 'const', 'class', 'struct', 'enum'): return 'field'
    if symkind in ('function', 'method', 'macro'): return 'call'
    if symkind in ('interface', 'type', 'trait'): return 'type'
    return 'value'
