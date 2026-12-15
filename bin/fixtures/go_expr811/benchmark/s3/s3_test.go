package s3_test

import (
	"io"
	"strings"
	"testing"

	"github.com/expr-lang/expr/file"
	"github.com/expr-lang/expr/parser/lexer"
)

type streamer interface {
	Reset(file.Source)
	Next() (lexer.Token, error)
}

func stream(l streamer, src string) ([]lexer.Token, error) {
	l.Reset(file.NewSource(src))
	var out []lexer.Token
	for i := 0; i < 10000; i++ {
		tok, err := l.Next()
		if err == io.EOF {
			return out, nil
		}
		if err != nil {
			return out, err
		}
		out = append(out, tok)
	}
	return out, nil
}

var inputs = []string{
	"a + 12",
	"foo.bar(1, 2.5) | len()",
	`"quoted \"text\"" matches 'x'`,
	"[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13][1:3]",
	"a ?? b ? c : d // comment\n+ 1",
	"",
}

func TestS3(t *testing.T) {
	t.Run("S3.R1 a lexer returns the tokens one at a time and then io.EOF", func(t *testing.T) {
		l := lexer.New()
		toks, err := stream(l, "a + 12")
		if err != nil {
			t.Fatal(err)
		}
		if len(toks) != 4 {
			t.Fatalf("got %d tokens: %v", len(toks), toks)
		}
		want := []struct {
			k lexer.Kind
			v string
		}{{lexer.Identifier, "a"}, {lexer.Operator, "+"}, {lexer.Number, "12"}, {lexer.EOF, ""}}
		for i, w := range want {
			if toks[i].Kind != w.k || toks[i].Value != w.v {
				t.Fatalf("token %d = %v, want %v(%q)", i, toks[i], w.k, w.v)
			}
		}
		if _, err := l.Next(); err != io.EOF {
			t.Fatalf("Next after the end = %v, want io.EOF", err)
		}
	})
	t.Run("S3.R2 the streamed tokens equal the tokens of Lex", func(t *testing.T) {
		for _, in := range inputs {
			l := lexer.New()
			want, werr := lexer.Lex(file.NewSource(in))
			got, gerr := stream(l, in)
			if (werr == nil) != (gerr == nil) {
				t.Fatalf("%q: errors differ: %v vs %v", in, werr, gerr)
			}
			if werr != nil {
				continue
			}
			if len(got) != len(want) {
				t.Fatalf("%q: %d tokens, Lex gives %d", in, len(got), len(want))
			}
			for i := range want {
				if got[i] != want[i] {
					t.Fatalf("%q token %d: %v vs %v", in, i, got[i], want[i])
				}
			}
		}
	})
	t.Run("S3.R3 a lexing error is returned by Next after the tokens before it", func(t *testing.T) {
		l := lexer.New()
		toks, err := stream(l, `a "abc`)
		if err == nil || !strings.Contains(err.Error(), "not terminated") {
			t.Fatalf("err = %v", err)
		}
		if len(toks) != 1 || toks[0].Value != "a" {
			t.Fatalf("tokens before the error: %v", toks)
		}
		_, lerr := lexer.Lex(file.NewSource(`a "abc`))
		if lerr == nil || lerr.Error() != err.Error() {
			t.Fatalf("Lex error %v differs from %v", lerr, err)
		}
	})
}
