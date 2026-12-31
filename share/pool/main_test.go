package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"
)

func fixture(t *testing.T, rows []credential, handle http.HandlerFunc) *pool {
	t.Helper()
	s := httptest.NewServer(handle)
	t.Cleanup(s.Close)
	u, _ := url.Parse(s.URL)
	path := t.TempDir() + "/status.json"
	data, _ := json.Marshal(map[string]any{"ranking": rows})
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	return &pool{endpoint: s.URL, key: "owner", policy: policy{Status: path, Holds: map[string]time.Time{"antigravity": time.Now().Add(time.Hour)}}, client: s.Client(), startup: time.Second, passthrough: httputil.NewSingleHostReverseProxy(u), blocked: map[string]time.Time{}}
}
func send(p *pool, model string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", "/v1/messages?beta=true", strings.NewReader(fmt.Sprintf(`{"model":%q,"messages":[]}`, model)))
	r.Header.Set("Authorization", "Bearer owner")
	w := httptest.NewRecorder()
	p.ServeHTTP(w, r)
	return w
}
func TestHoldAndExhaustion(t *testing.T) {
	now := time.Now()
	rows := []credential{
		{Provider: "antigravity", Model: "gemini-test", Priority: 100, Weight: 100},
		{Provider: "xai", Model: "grok-test", Priority: 100, Weight: 1, Unavailable: true, Retry: now.Add(time.Minute)},
		{Provider: "antigravity", Model: "claude-test", Priority: 100, Weight: 10},
	}
	p := fixture(t, rows, func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		w.Write(b)
	})
	for _, test := range []struct {
		after time.Duration
		size  int
	}{{0, 0}, {time.Minute, 1}, {2 * time.Hour, 2}} {
		ranked, _, err := p.candidates("session1", now.Add(test.after))
		if err != nil || len(ranked) != test.size {
			t.Fatalf("bad ranking at +%v %v %v", test.after, ranked, err)
		}
	}
	if w := send(p, "all"); w.Code != 429 || w.Header().Get("Retry-After") != "60" {
		t.Fatal(w)
	}
	if w := send(p, "gemini-test"); w.Code != 200 || !strings.Contains(w.Body.String(), "gemini-test") {
		t.Fatal(w)
	}
}
func TestRetryBeforeOutput(t *testing.T) {
	for _, mode := range []string{"429", "402", "500", "stall", "sseError", "validation", "partial"} {
		t.Run(mode, func(t *testing.T) {
			rows := []credential{{Provider: "a", Model: "first", Priority: 100, Weight: 1}, {Provider: "b", Model: "second", Priority: 90, Weight: 1}}
			p := fixture(t, rows, func(w http.ResponseWriter, r *http.Request) {
				b, _ := io.ReadAll(r.Body)
				if !strings.Contains(string(b), "first(high)") {
					w.Write([]byte("second"))
					return
				}
				switch mode {
				case "402":
					http.Error(w, "exhausted", 402)
				case "429":
					http.Error(w, "limited", 429)
				case "500":
					http.Error(w, "internal", 500)
				case "validation":
					http.Error(w, "invalid", 400)
				case "stall":
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, ": heartbeat\n\n")
					w.(http.Flusher).Flush()
					<-r.Context().Done()
				case "sseError":
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "event: ping\ndata: {\"type\":\"ping\"}\n\nevent: error\ndata: {}\n\n")
				case "partial":
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "event: message_start\ndata: {\"type\":\"message_start\"}\n\nevent: error\ndata: {}\n\n")
				}
			})
			p.startup = 150 * time.Millisecond
			w := send(p, "all(high)")
			if mode == "validation" {
				if w.Code != 400 {
					t.Fatal(w)
				}
				return
			}
			if mode == "partial" {
				if !strings.Contains(w.Body.String(), "message_start") {
					t.Fatal(w)
				}
				return
			}
			if w.Code != 200 || w.Body.String() != "second" {
				t.Fatal(w)
			}
			if ranked, _, _ := p.candidates("session1", time.Now()); len(ranked) != 1 || ranked[0].model != "second" {
				t.Fatal(ranked)
			}
		})
	}
}
func TestSessionDistribution(t *testing.T) {
	rows := []credential{{Provider: "a", Model: "first", Priority: 100, Weight: 1}, {Provider: "b", Model: "second", Priority: 100, Weight: 3}}
	p := fixture(t, rows, nil)
	counts := map[string]int{}
	for i := range 200 {
		id := fmt.Sprint(i)
		a, _, _ := p.candidates(id, time.Now())
		b, _, _ := p.candidates(id, time.Now())
		if a[0].model != b[0].model {
			t.Fatal("unstable")
		}
		counts[a[0].model]++
	}
	if counts["first"] < 30 || counts["first"] > 70 {
		t.Fatal(counts)
	}
}
func TestIsolation(t *testing.T) {
	p := fixture(t, nil, nil)
	for _, test := range []struct {
		key, path string
		code      int
	}{{"other", "/v1/models", 401}, {"owner", "/v8/management", 404}, {"owner", "/v1/../v8/management", 404}} {
		r := httptest.NewRequest("GET", test.path, nil)
		r.Header.Set("X-Api-Key", test.key)
		w := httptest.NewRecorder()
		p.ServeHTTP(w, r)
		if w.Code != test.code {
			t.Fatal(w)
		}
	}
}

func TestAllRateLimitedWithHold(t *testing.T) {
	rows := []credential{
		{Provider: "codex", Model: "one", Priority: 100, Weight: 1},
		{Provider: "xai", Model: "two", Priority: 50, Weight: 1},
		{Provider: "antigravity", Model: "gemini-test", Priority: 10, Weight: 1},
	}
	p := fixture(t, rows, func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		if strings.Contains(string(b), "gemini-test") {
			t.Error("held model contacted")
			return
		}
		if strings.Contains(string(b), "one") {
			w.Header().Set("Retry-After", "93")
		} else {
			w.Header().Set("Retry-After", "55")
		}
		http.Error(w, "exhausted", 429)
	})
	for range 2 {
		w := send(p, "all")
		if w.Code != 429 || w.Header().Get("Retry-After") != "55" {
			t.Fatal(w)
		}
	}
}

func TestCompleteEventBeforeCommit(t *testing.T) {
	pad := strings.Repeat("x", 9000)
	success := "event: message_start\r\ndata: {\"type\":\"message_start\",\"text\":\"" + pad + "\"}\r\n\r\n"
	failure := "event:error\ndata: {}\n\n"
	for _, tc := range []struct {
		name, input, prefix string
	}{
		{"long comment and error", ":" + pad + "\n\n" + failure, ""},
		{"long error", "data: {\"detail\":\"" + pad + "\",\"type\":\"error\"}\n\n", ""},
		{"ping field", "data: {}\nevent: ping\n\n" + failure, ""},
		{"split error", "data: {\r\ndata: \"type\": \"error\"}\r\n\r\n", ""},
		{"no delimiter", "data: {\"type\":\"message_start\"}\n", ""},
		{"too large", ":" + strings.Repeat("x", 1<<20) + "\n\n" + success, ""},
		{"message then error", success + failure, success},
	} {
		t.Run(tc.name, func(t *testing.T) {
			res := &http.Response{Body: io.NopCloser(strings.NewReader(tc.input)), Header: http.Header{"Content-Type": {"text/event-stream; charset=utf-8"}}}
			prefix, tail, err := firstResponse(res)
			if tc.prefix == "" {
				if err == nil || len(prefix) > 0 {
					t.Fatalf("committed %d bytes before a complete message", len(prefix))
				}
				return
			}
			if err != nil || string(prefix) != tc.prefix {
				t.Fatalf("wrong boundary at %d bytes: %v", len(prefix), err)
			}
			rest, err := io.ReadAll(tail)
			if err != nil || string(prefix)+string(rest) != tc.input {
				t.Fatal("lost streaming bytes")
			}
		})
	}
}
