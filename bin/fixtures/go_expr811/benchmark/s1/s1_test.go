package s1_test

import (
	"testing"

	"github.com/expr-lang/expr/internal/ring"
)

func panics(f func()) (p bool) {
	defer func() { p = recover() != nil }()
	f()
	return false
}

func TestS1(t *testing.T) {
	t.Run("S1.R1 a new ring is empty and holds no memory yet", func(t *testing.T) {
		for _, n := range []int{1, 3, 10, 64} {
			r := ring.New[int](n)
			if r.Len() != 0 || r.Cap() != 0 {
				t.Fatalf("chunk %d: len=%d cap=%d, want 0 0", n, r.Len(), r.Cap())
			}
		}
		s := ring.New[string](2)
		if s.Len() != 0 || s.Cap() != 0 {
			t.Fatalf("string ring not empty")
		}
	})
	t.Run("S1.R2 New rejects a chunk size below one", func(t *testing.T) {
		for _, n := range []int{0, -1, -50} {
			if !panics(func() { ring.New[int](n) }) {
				t.Fatalf("New(%d) did not panic", n)
			}
		}
		if panics(func() { ring.New[int](1) }) {
			t.Fatalf("New(1) panicked")
		}
	})
	t.Run("S1.R3 Reset keeps an empty ring empty", func(t *testing.T) {
		r := ring.New[int](4)
		r.Reset()
		if r.Len() != 0 || r.Cap() != 0 {
			t.Fatalf("len=%d cap=%d after Reset", r.Len(), r.Cap())
		}
	})
}
