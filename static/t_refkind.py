import os, sys; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tsdefs, refkind
def find(lang, path, code, needle, nth=0, symkind=None):
    src=code.encode(); info=tsdefs.parse_file(lang,path,src)
    root=info['root']; idx=-1
    for _ in range(nth+1): idx=code.index(needle, idx+1)
    row=code.count('\n',0,idx); col=idx-(code.rfind('\n',0,idx)+1)
    return refkind.classify(root,row,col,row,col+len(needle),symkind)
T=[
('typescript','a.ts',"import {f} from './x';\nconst a: Foo = {};\nfoo(f(1));\nconst b = new Bar();\nlet c = cfg.target;\nlet d = cfg.opts.fn(2);\ntype T = typeof K;\nlet k = K + 1;\nclass A extends Base implements Iface {}\nconst o = {target: 1};\n",
 [('Foo','type',0),('f','call',1),('Bar','call',0),('target','field',0),('fn','call',0),('K','type',0),('K','value',1),('Base','value',0),('Iface','type',0)]),
('python','a.py',"def f(x: Foo, y: list[Bar]) -> Baz:\n    z = helper(1)\n    w = mod.func(2)\n    q = CONST + 1\n    v = obj.attr\n    return isinstance(z, Cls)\nclass A(Base): pass\n",
 [('Foo','type',0),('Bar','type',0),('Baz','type',0),('helper','call',0),('func','call',0),('CONST','value',0),('attr','field',0),('Cls','forward',0),('Base','value',0)]),
('go','a.go',"package p\nfunc f(x Foo) *Bar {\n\ty := Make(1)\n\tz := Foo{A: 1}\n\tw := pkg.K\n\tx.Run()\n\treturn nil\n}\n",
 [('Foo','type',0),('Bar','type',0),('Make','call',0),('Foo','call',1),('A','field',0),('K','value',0),('Run','call',0)]),
('rust','a.rs',"fn f(x: Foo) -> Bar {\n    let y = make(1);\n    let z = Foo { a: 1 };\n    let w = Foo::new();\n    let k = K;\n    x.run();\n    println!(\"a\");\n    y\n}\n",
 [('Foo','type',0),('Bar','type',0),('make','call',0),('Foo','call',1),('new','call',0),('K','value',0),('run','call',0),('println','call',0)]),
('python','b.py',"def g(ssl_context, a):\n    h(ssl_context=ssl_context)\n    k(a, 1)\n    return Client(ssl_context)\n    v = ssl_context + 1\n",
 [('ssl_context','forward',1),('ssl_context','forward',2),('a','forward',1),('ssl_context','forward',3),('ssl_context','value',4)]),
('go','b.go',"package p\nfunc f(cfg Cfg) {\n\tNew(cfg)\n\t_ = T{Field: cfg}\n\tcfg.Run()\n}\n",
 [('cfg','forward',1),('cfg','forward',2),('cfg','value',3)]),
('rust','b.rs',"fn f(cfg: Cfg) {\n    new(cfg);\n    let t = T { field: cfg };\n    let u = T { cfg };\n}\n",
 [('cfg','forward',1),('cfg','forward',2),('cfg','forward',3)]),
]
bad=0
for lang,path,code,cases in T:
    for needle,exp,nth in cases:
        sk={'call':'function','value':'const','type':None,'field':'field'}.get(exp)
        # use realistic definition kinds
        sk={'Foo':'class','Bar':'class','Baz':'class','Iface':'interface','Cls':'class','Base':'class','f':'function','K':'const','CONST':'const','target':'field','a':'field','A':'field','attr':'field','fn':'method','func':'function','helper':'function','Make':'function','Run':'method','run':'method','make':'function','new':'function','println':'macro','ssl_context':'const','cfg':'const'}.get(needle)
        if lang=='typescript' and needle=='Foo': sk='interface'
        if lang=='typescript' and needle=='K' : sk='const'
        got=find(lang,path,code,needle,nth,sk)
        flag='' if got==exp else '   <-- MISMATCH'
        if flag: bad+=1
        print(lang,needle,nth,exp,got,flag)
print('bad',bad)
