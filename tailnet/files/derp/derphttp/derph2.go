// Copyright (c) Tailscale Inc & contributors
// SPDX-License-Identifier: BSD-3-Clause

//go:build !js

package derphttp

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"tailscale.com/envknob"
)

var forceH2DERP = envknob.RegisterBool("TS_DEBUG_DERP_H2_CLIENT")

// H2OnlyRegionID is the sole DERP region reachable over /derp/h2 (oc1).
const H2OnlyRegionID = 900

// UseH2Stream reports whether /derp/h2 split-stream transport is enabled.
func UseH2Stream() bool {
	return forceH2DERP() || os.Getenv("TAILCAT_FORCE_H2") != ""
}

func useH2Stream() bool {
	return UseH2Stream()
}

func newH2HTTPClient() *http.Client {
	tr := &http.Transport{
		ForceAttemptHTTP2: true,
		Proxy:             http.ProxyFromEnvironment,
		TLSClientConfig:   &tls.Config{MinVersion: tls.VersionTLS12},
	}
	return &http.Client{Transport: tr}
}

func h2UserAgent() string {
	if ua := os.Getenv("TAILCAT_USER_AGENT"); ua != "" {
		return ua
	}
	return "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
}

func dialH2Stream(ctx context.Context, derpURL string) (net.Conn, error) {
	u, err := url.Parse(derpURL)
	if err != nil {
		return nil, err
	}
	u.Path = "/derp/h2"
	var sidBytes [16]byte
	if _, err := rand.Read(sidBytes[:]); err != nil {
		return nil, err
	}
	sid := hex.EncodeToString(sidBytes[:])
	q := u.Query()
	q.Set("sid", sid)
	u.RawQuery = q.Encode()
	endpoint := u.String()

	hc := newH2HTTPClient()
	streamCtx, cancel := context.WithCancel(context.Background())

	initDone := make(chan struct{})
	go func() {
		select {
		case <-ctx.Done():
			cancel()
		case <-initDone:
		}
	}()

	req, err := http.NewRequestWithContext(streamCtx, "GET", endpoint, nil)
	if err != nil {
		close(initDone)
		cancel()
		return nil, err
	}
	req.Header.Set("User-Agent", h2UserAgent())
	req.Header.Set("Accept", "application/octet-stream")

	resp, err := hc.Do(req)
	close(initDone)
	if err != nil {
		cancel()
		return nil, fmt.Errorf("derp/h2 GET failed: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		resp.Body.Close()
		cancel()
		return nil, fmt.Errorf("derp/h2 GET status %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}

	return &h2ClientConn{
		hc:       hc,
		endpoint: endpoint,
		body:     resp.Body,
		ctx:      streamCtx,
		cancel:   cancel,
		remote:   h2Addr(u.Host),
	}, nil
}

type h2Addr string

func (a h2Addr) Network() string { return "derp-h2" }
func (a h2Addr) String() string  { return string(a) }

type h2ClientConn struct {
	hc       *http.Client
	endpoint string
	body     io.ReadCloser
	ctx      context.Context
	cancel   context.CancelFunc
	remote   net.Addr

	writeMu sync.Mutex
	closed  atomic.Bool
}

func (c *h2ClientConn) Read(p []byte) (int, error) {
	return c.body.Read(p)
}

func (c *h2ClientConn) Write(p []byte) (int, error) {
	if c.closed.Load() {
		return 0, net.ErrClosed
	}
	if len(p) == 0 {
		return 0, nil
	}
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	if c.closed.Load() {
		return 0, net.ErrClosed
	}

	reqCtx, cancel := context.WithTimeout(c.ctx, 15*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, "POST", c.endpoint, bytes.NewReader(p))
	if err != nil {
		return 0, err
	}
	req.Header.Set("User-Agent", h2UserAgent())
	req.Header.Set("Content-Type", "application/octet-stream")
	req.ContentLength = int64(len(p))

	resp, err := c.hc.Do(req)
	if err != nil {
		return 0, err
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusNoContent && resp.StatusCode != http.StatusOK {
		return 0, fmt.Errorf("derp/h2 POST status %d", resp.StatusCode)
	}
	return len(p), nil
}

func (c *h2ClientConn) Close() error {
	if c.closed.Swap(true) {
		return nil
	}
	c.cancel()
	return c.body.Close()
}

func (c *h2ClientConn) LocalAddr() net.Addr                { return h2Addr("local") }
func (c *h2ClientConn) RemoteAddr() net.Addr               { return c.remote }
func (c *h2ClientConn) SetDeadline(t time.Time) error      { return nil }
func (c *h2ClientConn) SetReadDeadline(t time.Time) error  { return nil }
func (c *h2ClientConn) SetWriteDeadline(t time.Time) error { return nil }
