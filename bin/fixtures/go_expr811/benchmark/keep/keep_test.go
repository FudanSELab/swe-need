package keep_test

import (
	"testing"

	"github.com/expr-lang/expr"
	"github.com/expr-lang/expr/file"
	"github.com/expr-lang/expr/parser"
	"github.com/expr-lang/expr/parser/lexer"
)

func TestKeep(t *testing.T) {
	t.Run("KEEP.R1 existing lexing, parsing and evaluation behaviour stays", func(t *testing.T) {
		toks, err := lexer.Lex(file.NewSource("a + 1"))
		if err != nil || len(toks) != 4 || toks[0].Value != "a" || toks[3].Kind != lexer.EOF {
			t.Fatalf("Lex: %v %v", toks, err)
		}
		tree, err := parser.Parse("a.b + 1")
		if err != nil || tree.Node.String() != "a.b + 1" {
			t.Fatalf("Parse: %v %v", tree, err)
		}
		if line, ok := file.NewSource("x\ny").Snippet(2); !ok || line != "y" {
			t.Fatalf("Snippet = %q %v", line, ok)
		}
		if out, err := expr.Eval("1 + 2", nil); err != nil || out != 3 {
			t.Fatalf("Eval = %v %v", out, err)
		}
		if _, err := expr.Compile("1 +"); err == nil {
			t.Fatal("Compile accepted 1 +")
		}
	})
}
