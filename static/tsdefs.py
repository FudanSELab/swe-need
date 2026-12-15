"""Syntax layer: tree-sitter definitions, identifier tokens and top-level structure of one source file."""
import re
import tree_sitter as ts

_P = {}


def parser(lang, path=''):
    key = lang + (':tsx' if path.endswith('.tsx') else '')
    if key not in _P:
        if lang == 'python': import tree_sitter_python as m; L = m.language()
        elif lang == 'go': import tree_sitter_go as m; L = m.language()
        elif lang == 'rust': import tree_sitter_rust as m; L = m.language()
        elif lang == 'javascript': import tree_sitter_javascript as m; L = m.language()
        else:
            import tree_sitter_typescript as m
            L = m.language_tsx() if path.endswith('.tsx') else m.language_typescript()
        _P[key] = ts.Parser(ts.Language(L))
    return _P[key]


IDENT = {'identifier', 'property_identifier', 'type_identifier', 'field_identifier', 'shorthand_property_identifier',
         'shorthand_property_identifier_pattern', 'package_identifier', 'private_property_identifier'}
CALLABLE = {'function', 'method', 'class', 'struct', 'trait', 'enum', 'interface', 'impl', 'macro'}
COMMENT = ('//', '/*', '*', '#', '"""', "'''")


class Def:
    __slots__ = ('kind', 'name', 'qual', 'nl', 'nc', 'start', 'end', 'sig_end', 'parent', 'exported', 'vis', 'idx', 'nested')

    def __init__(self, **k):
        for s in self.__slots__: setattr(self, s, k.get(s))

    def as_json(self):
        return {'kind': self.kind, 'qual': self.qual, 'name_line': self.nl + 1, 'start': self.start + 1, 'end': self.end + 1,
                'exported': self.exported, 'vis': self.vis}


def _t(n, src): return src[n.start_byte:n.end_byte].decode('utf8', 'replace')


def _body_row(n):
    b = n.child_by_field_name('body')
    return b.start_point[0] if b is not None else n.end_point[0]


def parse_file(lang, path, src):
    """-> dict(defs=[Def], tokens=[(line, col, text)], top=[(start,end,type)], imports_end=int, reexports=[specifier], src_lines)"""
    tree = parser(lang, path).parse(src)
    root = tree.root_node
    defs, tokens = [], []
    exported_names = set(); reexports = []

    def add(kind, name_node, node, parent, exported=False, vis=None, qual_prefix=None, nested=False, span_node=None):
        name = _t(name_node, src)
        sn = span_node or node
        pq = defs[parent].qual if parent is not None else ''
        qual = (qual_prefix + '.' + name) if qual_prefix else ((pq + '.' + name) if pq else name)
        d = Def(kind=kind, name=name, qual=qual, nl=name_node.start_point[0], nc=name_node.start_point[1], start=sn.start_point[0],
                end=sn.end_point[0], sig_end=_body_row(node), parent=parent, exported=exported, vis=vis, idx=len(defs), nested=nested)
        defs.append(d)
        return d.idx

    def in_func(par):
        while par is not None:
            if defs[par].kind in ('function', 'method'): return True
            par = defs[par].parent
        return False

    # ------------------------------------------------------------ per-language walkers
    def walk_py(n, parent, exp):
        t = n.type
        me = parent
        if t == 'decorated_definition':
            inner = n.child_by_field_name('definition')
            if inner is not None:
                nm = inner.child_by_field_name('name')
                if nm is not None:
                    kind = 'class' if inner.type == 'class_definition' else ('method' if parent is not None and defs[parent].kind == 'class' else 'function')
                    me = add(kind, nm, inner, parent, span_node=n, nested=in_func(parent))
                    for c in inner.children:
                        if c.type in IDENT: tokens.append((c.start_point[0], c.start_point[1], _t(c, src)))
                        walk_py(c, me, False)
                    for c in n.children:
                        if c.start_byte != inner.start_byte or c.end_byte != inner.end_byte: walk_py(c, parent, False)
                    return
        elif t in ('function_definition', 'class_definition'):
            nm = n.child_by_field_name('name')
            kind = 'class' if t == 'class_definition' else ('method' if parent is not None and defs[parent].kind == 'class' else 'function')
            if nm is not None: me = add(kind, nm, n, parent, nested=in_func(parent))
        elif t == 'assignment' and (parent is None or defs[parent].kind == 'class') and n.parent is not None and n.parent.type == 'expression_statement':
            l = n.child_by_field_name('left')
            if l is not None and l.type == 'identifier': me = add('const' if parent is None else 'field', l, n, parent)
        for c in n.children:
            if c.type in IDENT: tokens.append((c.start_point[0], c.start_point[1], _t(c, src)))
            walk_py(c, me, False)

    def walk_go(n, parent, exp):
        t = n.type
        me = parent
        if t == 'function_declaration':
            me = add('function', n.child_by_field_name('name'), n, parent)
        elif t == 'method_declaration':
            rc = n.child_by_field_name('receiver'); rt = ''
            if rc is not None:
                m = re.search(r'\*?\s*([A-Za-z_]\w*)\s*(\[.*\])?\s*\)', _t(rc, src))
                rt = m.group(1) if m else ''
            me = add('method', n.child_by_field_name('name'), n, parent, qual_prefix=rt or None)
        elif t == 'type_spec' or t == 'type_alias':
            nm = n.child_by_field_name('name')
            ty = n.child_by_field_name('type')
            k = 'struct' if ty is not None and ty.type == 'struct_type' else ('interface' if ty is not None and ty.type == 'interface_type' else 'type')
            if nm is not None: me = add(k, nm, n, parent)
        elif t in ('const_spec', 'var_spec') and parent is None:
            for nm in n.children_by_field_name('name'):
                me = add('const', nm, n, parent)
        elif t == 'field_declaration' and parent is not None and defs[parent].kind == 'struct':
            for nm in n.children_by_field_name('name'): add('field', nm, n, parent)
        elif t in ('method_elem', 'method_spec') and parent is not None:
            nm = n.child_by_field_name('name')
            if nm is not None: add('method', nm, n, parent)
        for c in n.children:
            if c.type in IDENT: tokens.append((c.start_point[0], c.start_point[1], _t(c, src)))
            walk_go(c, me, False)

    def walk_rs(n, parent, exp):
        t = n.type
        me = parent
        vis = None
        for c in n.children:
            if c.type == 'visibility_modifier': vis = _t(c, src).strip()
        if t == 'function_item' or t == 'function_signature_item':
            me = add('function' if parent is None or defs[parent].kind not in ('impl', 'trait') else 'method', n.child_by_field_name('name'), n, parent, vis=vis, nested=in_func(parent),
                     exported=(vis == 'pub') or (parent is not None and defs[parent].kind == 'impl' and defs[parent].vis == 'trait-impl'))
        elif t in ('struct_item', 'enum_item', 'trait_item', 'union_item', 'type_item', 'mod_item'):
            kind = {'struct_item': 'struct', 'enum_item': 'enum', 'trait_item': 'trait', 'union_item': 'struct', 'type_item': 'type', 'mod_item': 'mod'}[t]
            nm = n.child_by_field_name('name')
            if nm is not None: me = add(kind, nm, n, parent, vis=vis, exported=(vis == 'pub'))
        elif t in ('const_item', 'static_item'):
            nm = n.child_by_field_name('name')
            if nm is not None: me = add('const', nm, n, parent, vis=vis, exported=(vis == 'pub'))
        elif t == 'macro_definition':
            nm = n.child_by_field_name('name')
            if nm is not None: me = add('macro', nm, n, parent)
        elif t == 'field_declaration' and parent is not None and defs[parent].kind == 'struct':
            nm = n.child_by_field_name('name')
            if nm is not None: add('field', nm, n, parent, vis=vis, exported=(vis == 'pub'))
        elif t == 'enum_variant' and parent is not None and defs[parent].kind == 'enum':
            nm = n.child_by_field_name('name')
            if nm is not None: add('field', nm, n, parent)
        elif t == 'impl_item':
            ty = n.child_by_field_name('type'); tr = n.child_by_field_name('trait')
            if ty is not None:
                tn = re.sub(r'<.*', '', _t(ty, src)).strip().lstrip('&').split('::')[-1]
                d = Def(kind='impl', name=tn, qual=tn, nl=ty.start_point[0], nc=ty.start_point[1], start=n.start_point[0], end=n.end_point[0],
                        sig_end=_body_row(n), parent=parent, exported=False, vis='trait-impl' if tr is not None else None, idx=len(defs), nested=False)
                defs.append(d); me = d.idx
        for c in n.children:
            if c.type in IDENT: tokens.append((c.start_point[0], c.start_point[1], _t(c, src)))
            walk_rs(c, me, False)

    import sys
    sys.setrecursionlimit(10000)
    walker = {'python': walk_py, 'go': walk_go, 'rust': walk_rs}.get(lang)
    if lang in ('typescript', 'javascript'):
        # track `export` ancestry per node: handled by walking export_statement children with exp=True for the direct declaration
        def walk_ts_exp(n, parent, exp):
            t = n.type
            if t == 'export_statement':
                if n.child_by_field_name('source') is not None:
                    reexports.append(_t(n.child_by_field_name('source'), src).strip('\'"'))
                    return
                for c in n.children:
                    if c.type == 'export_clause':
                        for s in c.named_children:
                            nm = s.child_by_field_name('name')
                            if nm is not None: exported_names.add(_t(nm, src))
                    else: walk_ts_exp(c, parent, True)
                return
            me = parent
            nm = n.child_by_field_name('name')
            sp = n.parent if (n.parent is not None and n.parent.type == 'export_statement') else n
            if t in ('function_declaration', 'generator_function_declaration', 'function_signature') and nm is not None:
                me = add('function', nm, n, parent, exp, span_node=sp, nested=in_func(parent))
            elif t in ('class_declaration', 'abstract_class_declaration') and nm is not None:
                me = add('class', nm, n, parent, exp, span_node=sp)
            elif t == 'interface_declaration' and nm is not None:
                me = add('interface', nm, n, parent, exp, span_node=sp)
            elif t == 'type_alias_declaration' and nm is not None:
                me = add('type', nm, n, parent, exp, span_node=sp)
            elif t == 'enum_declaration' and nm is not None:
                me = add('enum', nm, n, parent, exp, span_node=sp)
            elif t in ('method_definition', 'abstract_method_signature', 'method_signature') and nm is not None:
                me = add('method', nm, n, parent, False, span_node=n)
            elif t in ('public_field_definition', 'field_definition', 'property_signature') and nm is not None:
                v = n.child_by_field_name('value')
                me = add('method' if v is not None and v.type in ('arrow_function', 'function_expression') else 'field', nm, n, parent, False, span_node=n)
            elif t == 'variable_declarator' and nm is not None and nm.type == 'identifier' and not in_func(parent):
                v = n.child_by_field_name('value')
                decl = n.parent
                sp2 = decl.parent if decl.parent is not None and decl.parent.type == 'export_statement' else decl
                isf = v is not None and v.type in ('arrow_function', 'function_expression')
                me = add('function' if isf else 'const', nm, n, parent, exp, span_node=sp2)
                if isf: defs[me].sig_end = _body_row(v)
            for c in n.children:
                if c.type in IDENT: tokens.append((c.start_point[0], c.start_point[1], _t(c, src)))
                walk_ts_exp(c, me, False)
        walk_ts_exp(root, None, False)
        for d in defs:
            if d.parent is None and d.name in exported_names: d.exported = True
        # members of an exported class/interface are reachable through it
        for d in defs:
            if d.parent is not None and defs[d.parent].exported and d.kind in ('method', 'field'): d.exported = True
    else:
        walker(root, None, False)

    top = []
    for c in root.children:
        top.append((c.start_point[0], c.end_point[0], c.type, c.is_named))
    return {'defs': defs, 'tokens': tokens, 'top': top, 'reexports': reexports, 'lines': src.decode('utf8', 'replace').split('\n'),
            'exported_names': exported_names, 'root': root}


def innermost(defs, line, col=None, kinds=None):
    """innermost def whose span contains the line"""
    best = None
    for d in defs:
        if kinds and d.kind not in kinds: continue
        if d.start <= line <= d.end and (best is None or (d.end - d.start) <= (best.end - best.start)): best = d
    return best
