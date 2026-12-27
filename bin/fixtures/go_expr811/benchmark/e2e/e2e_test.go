package e2e_test

import (
	"io"
	"strconv"
	"strings"
	"testing"

	"github.com/expr-lang/expr"
	"github.com/expr-lang/expr/file"
	"github.com/expr-lang/expr/parser"
	"github.com/expr-lang/expr/parser/lexer"
)

func TestE2E(t *testing.T) {
	t.Run("E2E.R1 long expressions stream, parse and evaluate through the whole flow", func(t *testing.T) {
		var sb strings.Builder
		want := 0
		for i := 1; i <= 60; i++ {
			if i > 1 {
				sb.WriteString(" + ")
			}
			sb.WriteString(strconv.Itoa(i))
			want += i
		}
		src := sb.String()
		l := lexer.New()
		l.Reset(file.NewSource(src))
		n := 0
		for {
			if _, err := l.Next(); err == io.EOF {
				break
			} else if err != nil {
				t.Fatal(err)
			}
			n++
		}
		all, err := lexer.Lex(file.NewSource(src))
		if err != nil || len(all) != n {
			t.Fatalf("stream %d tokens, Lex %d, %v", n, len(all), err)
		}
		for i := 0; i < 5; i++ {
			tree, err := new(parser.Parser).Parse(src, nil)
			if err != nil || tree.Node.String() == "" {
				t.Fatalf("parse %d: %v", i, err)
			}
			out, err := expr.Eval(src, nil)
			if err != nil || out != want {
				t.Fatalf("Eval = %v %v, want %d", out, err, want)
			}
		}
	})
	t.Run("E2E.R2 a lexing error reads the same through the streaming lexer and the compiler", func(t *testing.T) {
		src := `a + "x`
		l := lexer.New()
		l.Reset(file.NewSource(src))
		var lerr error
		for lerr == nil {
			_, lerr = l.Next()
		}
		_, cerr := expr.Compile(src)
		if lerr == io.EOF || cerr == nil || !strings.Contains(cerr.Error(), lerr.Error()) {
			t.Fatalf("lexer error %v, compile error %v", lerr, cerr)
		}
	})
}
