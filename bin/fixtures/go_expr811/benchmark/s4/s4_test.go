package s4_test

import (
	"testing"

	"github.com/expr-lang/expr/parser"
)

var inputs = []string{"1 + 2 * 3", "a.b[0] + f(x, y)", `"s" + 'z'`, "map(items, {# * 2})", "a ? b : c ?? d", "[1, 2, 3][1:]", "!(a and b) or c"}

func TestS4(t *testing.T) {
	t.Run("S4.R1 a zero-value Parser parses like the Parse function", func(t *testing.T) {
		for _, in := range inputs {
			p := new(parser.Parser)
			got, err := p.Parse(in, nil)
			want, werr := parser.Parse(in)
			if err != nil || werr != nil {
				t.Fatalf("%q: %v %v", in, err, werr)
			}
			if got.Node.String() != want.Node.String() {
				t.Fatalf("%q: %s vs %s", in, got.Node, want.Node)
			}
		}
		var q parser.Parser
		if _, err := q.Parse("1+1", nil); err != nil {
			t.Fatal(err)
		}
	})
	t.Run("S4.R2 a Parser reports parse errors like the Parse function", func(t *testing.T) {
		for _, bad := range []string{"1 +", "(1", "a b", "1 + * 2"} {
			_, err := new(parser.Parser).Parse(bad, nil)
			_, werr := parser.Parse(bad)
			if err == nil || werr == nil || err.Error() != werr.Error() {
				t.Fatalf("%q: %v vs %v", bad, err, werr)
			}
		}
	})
}
