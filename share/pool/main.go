// Private Claude Messages endpoint for one T3 provider. CLIProxy handles
// OAuth, model conversion, per-account retries, and the shared clients as before.
package main

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"math/rand/v2"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type policy struct {
	ProxyPort   int                  `json:"proxy_port"`
	Credentials string               `json:"credentials"`
	Status      string               `json:"status"`
	SourceIPs   []string             `json:"source_ips"`
	Holds       map[string]time.Time `json:"holds"`
}

type credential struct {
	Provider, Model string
	Priority        int `json:"new_priority"`
	Weight          int `json:"new_weight"`
	Unavailable     bool
	Retry           time.Time `json:"retry_at"`
}

type pool struct {
	endpoint, key string
	policy        policy
	passthrough   http.Handler
	client        *http.Client
	startup       time.Duration
	mu            sync.Mutex
	blocked       map[string]time.Time
}
type choice struct {
	model            string
	priority, weight int
	score            float64
}

func (p *pool) candidates(session string, now time.Time) ([]choice, time.Time, error) {
	// The rebalancer replaces this file atomically. Only read routing fields.
	var state struct{ Ranking []credential }
	data, err := os.ReadFile(p.policy.Status)
	if err != nil || json.Unmarshal(data, &state) != nil || len(state.Ranking) == 0 {
		return nil, time.Time{}, errors.New("pool status unavailable")
	}
	groups := map[string]choice{}
	var next time.Time
	p.mu.Lock()
	defer p.mu.Unlock()
	for _, a := range state.Ranking {
		model := a.Model
		if model == "" || strings.EqualFold(model, "all") || a.Weight <= 0 {
			continue
		}
		if a.Provider == "antigravity" && !strings.HasPrefix(model, "gemini-") {
			continue
		}
		until := p.blocked[model]
		if a.Unavailable {
			if a.Retry.IsZero() {
				continue
			}
			if a.Retry.After(until) {
				until = a.Retry
			}
		}
		if hold := p.policy.Holds[a.Provider]; hold.After(until) {
			until = hold
		}
		if until.After(now) {
			if next.IsZero() || until.Before(next) {
				next = until
			}
			continue
		}
		c, ok := groups[model]
		if !ok || a.Priority > c.priority {
			c = choice{model: model, priority: a.Priority}
		}
		if c.priority == a.Priority {
			c.weight += a.Weight
		}
		groups[model] = c
	}
	// Weighted rendezvous hashing gives independent sessions stable preferences.
	// Never use first-message content or a shared client ID as a session.
	out := make([]choice, 0, len(groups))
	if session == "" {
		session = strconv.FormatUint(rand.Uint64(), 10)
	}
	for _, c := range groups {
		digest := sha256.Sum256([]byte(session + "\x00" + c.model))
		uniform := (float64(binary.BigEndian.Uint64(digest[:8])>>11) + 1) / (1 << 53)
		c.score = -math.Log(uniform) / float64(c.weight)
		out = append(out, c)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].priority != out[j].priority {
			return out[i].priority > out[j].priority
		}
		return out[i].score < out[j].score
	})
	return out, next, nil
}

func sessionID(r *http.Request, raw json.RawMessage) string {
	for _, k := range []string{"X-Claude-Code-Session-Id", "X-Session-Id", "X-Conversation-Id"} {
		if v := r.Header.Get(k); v != "" {
			return v
		}
	}
	var meta struct {
		User string `json:"user_id"`
	}
	json.Unmarshal(raw, &meta)
	var u struct {
		Session string `json:"session_id"`
	}
	json.Unmarshal([]byte(meta.User), &u)
	if u.Session != "" {
		return u.Session
	}
	if _, s, ok := strings.Cut(meta.User, "_session_"); ok {
		return s
	}
	return ""
}

func (p *pool) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	auth, _ := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	if auth == "" {
		auth = r.Header.Get("X-Api-Key")
	}
	if subtle.ConstantTimeCompare([]byte(auth), []byte(p.key)) != 1 {
		http.Error(w, "unauthorized", 401)
		return
	}
	r.Header.Del("X-Api-Key")
	r.Header.Set("Authorization", "Bearer "+p.key)
	switch r.URL.Path {
	case "/v1/models":
		if r.Method == "GET" {
			p.passthrough.ServeHTTP(w, r)
			return
		}
	case "/v1/messages", "/v1/messages/count_tokens":
		if r.Method == "POST" {
			p.messages(w, r)
			return
		}
	}
	http.NotFound(w, r)
}

func unavailable(w http.ResponseWriter, sec int) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Retry-After", strconv.Itoa(sec))
	w.WriteHeader(429)
	fmt.Fprintf(w, `{"type":"error","error":{"type":"rate_limit_error","message":"All eligible credentials for model all are cooling down. Retry in %d seconds."}}`, sec)
}

func (p *pool) messages(w http.ResponseWriter, r *http.Request) {
	var src io.Reader = r.Body
	switch strings.ToLower(r.Header.Get("Content-Encoding")) {
	case "", "identity":
	case "gzip":
		dec, err := gzip.NewReader(src)
		if err != nil {
			http.Error(w, "invalid gzip", 400)
			return
		}
		defer dec.Close()
		src = dec
	default:
		http.Error(w, "unsupported encoding", 415)
		return
	}
	const maxBody = 64 << 20
	data, err := io.ReadAll(io.LimitReader(src, maxBody+1))
	if err != nil || len(data) > maxBody {
		http.Error(w, "invalid or oversized request", 413)
		return
	}
	var payload map[string]json.RawMessage
	var requested string
	if json.Unmarshal(data, &payload) != nil || json.Unmarshal(payload["model"], &requested) != nil {
		http.Error(w, "invalid message", 400)
		return
	}
	r.Header.Del("Content-Encoding")
	r.Header.Del("Content-Length")
	base, suffix, _ := strings.Cut(requested, "(")
	if !strings.EqualFold(strings.TrimSpace(base), "all") {
		r.Body = io.NopCloser(bytes.NewReader(data))
		r.ContentLength = int64(len(data))
		p.passthrough.ServeHTTP(w, r)
		return
	}
	if suffix != "" {
		suffix = "(" + suffix
	}
	now := time.Now()
	choices, next, err := p.candidates(sessionID(r, payload["metadata"]), now)
	if err != nil {
		http.Error(w, "account status unavailable", 503)
		return
	}
	if len(choices) == 0 {
		sec := 60
		if !next.IsZero() {
			sec = max(1, int(math.Ceil(next.Sub(now).Seconds())))
		}
		unavailable(w, sec)
		return
	}
	allLimited := true
	for _, c := range choices {
		payload["model"], _ = json.Marshal(c.model + suffix)
		body, _ := json.Marshal(payload)
		sent, limited := p.attempt(w, r, c.model, body)
		allLimited = allLimited && limited
		if sent || r.Context().Err() != nil {
			return
		}
	}
	if allLimited {
		now = time.Now()
		_, retry, _ := p.candidates("", now)
		sec := 30
		if retry.After(now) {
			sec = int(math.Ceil(retry.Sub(now).Seconds()))
		}
		unavailable(w, sec)
		return
	}
	http.Error(w, "No eligible provider returned a response in time.", 503)
}

// Read through any SSE comments and keepalives before committing response
// headers. Once a message starts, never replay the request.
func firstResponse(r *http.Response) ([]byte, io.Reader, error) {
	br := bufio.NewReader(r.Body)
	if !strings.EqualFold(strings.TrimSpace(strings.SplitN(r.Header.Get("Content-Type"), ";", 2)[0]), "text/event-stream") {
		_, err := br.Peek(1)
		return nil, br, err
	}
	const maxPrefix = 1 << 20
	var prefix, data bytes.Buffer
	var event string
	for prefix.Len() < maxPrefix {
		// ReadSlice may split a line, including a comment, in the middle of
		// a field. Retain the original bytes and parse only complete lines.
		start := prefix.Len()
		for {
			part, err := br.ReadSlice('\n')
			if len(part) > maxPrefix-prefix.Len() {
				return nil, nil, errors.New("initial event too large")
			}
			prefix.Write(part)
			if err == nil {
				break
			}
			if !errors.Is(err, bufio.ErrBufferFull) {
				return nil, nil, err
			}
		}
		line := bytes.TrimSuffix(bytes.TrimSuffix(prefix.Bytes()[start:], []byte("\n")), []byte("\r"))
		if len(line) > 0 {
			field, value, _ := bytes.Cut(line, []byte(":"))
			value = bytes.TrimPrefix(value, []byte(" "))
			switch string(field) {
			case "event":
				event = string(value)
			case "data":
				data.Write(value)
				data.WriteByte('\n')
			}
			continue
		}
		// A blank line ends the event. Its type can come after the data.
		var e struct{ Type string }
		body := bytes.TrimSpace(data.Bytes())
		_ = json.Unmarshal(body, &e)
		if event == "error" || e.Type == "error" {
			return nil, nil, errors.New("stream error")
		}
		if len(body) > 0 && event != "ping" && e.Type != "ping" {
			return prefix.Bytes(), br, nil
		}
		data.Reset()
		event = ""
	}
	return nil, nil, errors.New("no initial event")
}

func (p *pool) attempt(w http.ResponseWriter, r *http.Request, model string, body []byte) (sent, limited bool) {
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	timer := time.AfterFunc(p.startup, cancel)
	defer timer.Stop()
	req, err := http.NewRequestWithContext(ctx, "POST", p.endpoint+r.URL.RequestURI(), bytes.NewReader(body))
	if err != nil {
		http.Error(w, "invalid request", 400)
		return true, false
	}
	req.Header = r.Header.Clone()
	req.Header.Set("Accept-Encoding", "identity")
	for _, k := range []string{"Connection", "Transfer-Encoding", "Proxy-Authorization", "Upgrade", "Forwarded", "X-Forwarded-For", "X-Forwarded-Host"} {
		req.Header.Del(k)
	}
	resp, err := p.client.Do(req)
	var prefix []byte
	var tail io.Reader
	code := 0
	if err == nil {
		defer resp.Body.Close()
		code = resp.StatusCode
		if code >= 300 && code < 400 || code == 408 || code == 429 || code == 401 || code == 402 || code == 403 || code == 404 || code >= 500 {
			err = errors.New("provider failure")
		} else {
			prefix, tail, err = firstResponse(resp)
		}
	}
	if !timer.Stop() || err != nil {
		if r.Context().Err() == nil {
			log.Printf("auto %s unavailable (status %d)", model, code)
			p.mu.Lock()
			backoff := 30
			if code == 429 || code == 402 {
				if sec, parseErr := strconv.Atoi(resp.Header.Get("Retry-After")); parseErr == nil {
					backoff = max(30, min(300, sec))
				}
			}
			p.blocked[model] = time.Now().Add(time.Duration(backoff) * time.Second)
			p.mu.Unlock()
		}
		return false, code == 429 || code == 402
	}
	for k, v := range resp.Header {
		if k != "Connection" && k != "Transfer-Encoding" {
			w.Header()[k] = v
		}
	}
	w.WriteHeader(code)
	if len(prefix) > 0 {
		if _, err = w.Write(prefix); err != nil {
			return true, false
		}
		http.NewResponseController(w).Flush()
	}
	buf := make([]byte, 32*1024)
	for {
		n, e := tail.Read(buf)
		if n > 0 {
			if _, err = w.Write(buf[:n]); err != nil {
				break
			}
			if len(prefix) > 0 {
				http.NewResponseController(w).Flush()
			}
		}
		if e != nil {
			break
		}
	}
	return true, false
}

func main() {
	var cfg policy
	data, err := os.ReadFile("policy.json")
	if err != nil || json.Unmarshal(data, &cfg) != nil || len(cfg.SourceIPs) == 0 || cfg.ProxyPort < 1 || cfg.ProxyPort > 65535 {
		log.Fatal("missing or invalid local pool policy")
	}
	b, err := os.ReadFile(cfg.Credentials)
	if err != nil {
		log.Fatal("missing pool credentials")
	}
	key := ""
	for _, line := range strings.Split(string(b), "\n") {
		if k, s, ok := strings.Cut(line, "="); ok && k == "API_KEY" {
			key = strings.TrimSpace(s)
			break
		}
	}
	if key == "" {
		log.Fatal("missing pool credentials")
	}
	u, _ := url.Parse("http://127.0.0.1:" + strconv.Itoa(cfg.ProxyPort))
	p := &pool{
		endpoint: u.String(), key: key, policy: cfg,
		client:      &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		passthrough: httputil.NewSingleHostReverseProxy(u), startup: 30 * time.Second, blocked: map[string]time.Time{},
	}
	allowed := map[string]bool{}
	for _, host := range cfg.SourceIPs {
		allowed[host] = true
	}
	port, err := strconv.Atoi(os.Getenv("PORT"))
	if err != nil || port < 1 || port > 65535 || port == cfg.ProxyPort {
		log.Fatal("missing or invalid PORT")
	}
	server := &http.Server{
		Addr:              "0.0.0.0:" + strconv.Itoa(port),
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       90 * time.Second,
		IdleTimeout:       90 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			host, _, _ := net.SplitHostPort(r.RemoteAddr)
			if !allowed[host] {
				http.NotFound(w, r)
				return
			}
			p.ServeHTTP(w, r)
		}),
	}
	log.Fatal(server.ListenAndServe())
}
