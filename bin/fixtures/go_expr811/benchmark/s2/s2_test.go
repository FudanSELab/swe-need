package s2_test

import (
	"testing"

	"github.com/expr-lang/expr/internal/ring"
)

func TestS2(t *testing.T) {
	t.Run("S2.R1 Dequeue returns values oldest first and reports false when empty", func(t *testing.T) {
		for _, chunk := range []int{1, 3, 10} {
			r := ring.New[int](chunk)
			if v, ok := r.Dequeue(); ok || v != 0 {
				t.Fatalf("empty Dequeue = %d %v", v, ok)
			}
			for i := 1; i <= 25; i++ {
				r.Enqueue(i * 7)
			}
			if r.Len() != 25 {
				t.Fatalf("len = %d", r.Len())
			}
			for i := 1; i <= 25; i++ {
				v, ok := r.Dequeue()
				if !ok || v != i*7 {
					t.Fatalf("chunk %d: step %d got %d %v", chunk, i, v, ok)
				}
			}
			if _, ok := r.Dequeue(); ok || r.Len() != 0 {
				t.Fatalf("ring should be empty again")
			}
		}
	})
	t.Run("S2.R2 the capacity grows by whole chunks", func(t *testing.T) {
		r := ring.New[string](4)
		want := []int{4, 4, 4, 4, 8, 8, 8, 8, 12}
		for i, w := range want {
			r.Enqueue("x")
			if r.Cap() != w || r.Len() != i+1 {
				t.Fatalf("after %d enqueues: cap=%d len=%d, want cap %d", i+1, r.Cap(), r.Len(), w)
			}
		}
		r.Dequeue()
		before := r.Cap()
		r.Enqueue("y")
		if r.Cap() != before {
			t.Fatalf("capacity changed from %d to %d without a full ring", before, r.Cap())
		}
	})
	t.Run("S2.R3 Nth peeks at the n-th oldest value without changing the ring", func(t *testing.T) {
		r := ring.New[int](3)
		for i := 0; i < 7; i++ {
			r.Enqueue(100 + i)
		}
		r.Dequeue()
		r.Dequeue()
		for n := 0; n < 5; n++ {
			v, ok := r.Nth(n)
			if !ok || v != 102+n {
				t.Fatalf("Nth(%d) = %d %v", n, v, ok)
			}
		}
		for _, n := range []int{-1, 5, 6, 100} {
			if v, ok := r.Nth(n); ok || v != 0 {
				t.Fatalf("Nth(%d) = %d %v, want 0 false", n, v, ok)
			}
		}
		if r.Len() != 5 {
			t.Fatalf("Nth changed the ring: len=%d", r.Len())
		}
		if _, ok := ring.New[int](2).Nth(0); ok {
			t.Fatalf("Nth on a fresh ring")
		}
	})
	t.Run("S2.R4 mixed enqueue and dequeue calls behave like a FIFO queue", func(t *testing.T) {
		for _, chunk := range []int{1, 2, 5} {
			r := ring.New[int](chunk)
			var model []int
			seed := uint32(12345 + chunk)
			for step := 0; step < 600; step++ {
				seed = seed*1103515245 + 12345
				if (seed>>16)%3 != 0 {
					r.Enqueue(step)
					model = append(model, step)
				} else {
					v, ok := r.Dequeue()
					if len(model) == 0 {
						if ok {
							t.Fatalf("dequeued from an empty queue")
						}
					} else {
						if !ok || v != model[0] {
							t.Fatalf("step %d: got %d %v want %d", step, v, ok, model[0])
						}
						model = model[1:]
					}
				}
				if r.Len() != len(model) {
					t.Fatalf("step %d: len %d want %d", step, r.Len(), len(model))
				}
				for i := range model {
					if v, ok := r.Nth(i); !ok || v != model[i] {
						t.Fatalf("step %d: Nth(%d) = %d %v want %d", step, i, v, ok, model[i])
					}
				}
			}
		}
	})
	t.Run("S2.R5 Reset empties a filled ring and keeps its capacity", func(t *testing.T) {
		r := ring.New[*int](3)
		for i := 0; i < 5; i++ {
			x := i
			r.Enqueue(&x)
		}
		c := r.Cap()
		r.Reset()
		if r.Len() != 0 || r.Cap() != c {
			t.Fatalf("len=%d cap=%d, want 0 %d", r.Len(), r.Cap(), c)
		}
		if _, ok := r.Dequeue(); ok {
			t.Fatalf("Dequeue after Reset returned a value")
		}
		x := 9
		r.Enqueue(&x)
		if v, ok := r.Dequeue(); !ok || *v != 9 {
			t.Fatalf("ring unusable after Reset")
		}
	})
}
