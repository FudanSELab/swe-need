### Add a reusable parser on top of a streaming lexer

The expression language lexes a whole source into a slice of tokens before parsing it, and every parse allocates a new parser. Currently there is no way to lex or parse incrementally or to reuse the objects.

Add a ring buffer in `internal/ring`, a streaming lexer in `parser/lexer` and a reusable `Parser` in `parser`. `New` in `internal/ring` takes the chunk size and returns an empty ring of any element type; `Len` and `Cap` report the number of stored values and the allocated slots; `Enqueue` adds a value, `Dequeue` removes the oldest one, `Nth` reads the n-th oldest one and `Reset` empties the ring.

A new ring must be empty: its `Len` and `Cap` are 0. `New` must panic when the chunk size is below one. `Reset` must empty a ring and keep its capacity. `Enqueue` must grow the capacity by the chunk size when the ring is full. `Dequeue` must remove and return the oldest value and report false on an empty ring. `Nth` must return the n-th oldest value (zero-based) without changing the ring and report false when n is out of range.

`New` in `parser/lexer` returns a reusable lexer. Its `Reset` takes a source of type `file.Source` and starts over before the first `Next`. Its `Next` must return the next token and `io.EOF` after the last one. The tokens streamed by `Next` must equal the tokens `Lex` returns. A lexing error must be returned by `Next` after the tokens that precede it, and its message must be the one `Lex` reports.

The zero value of `Parser` must be ready for use and must parse like `parser.Parse`: `Parse` takes the input string and a configuration, which may be nil, and returns the tree and an error. A `Parser` must report parse errors like `parser.Parse`. Existing behaviour must keep working.
