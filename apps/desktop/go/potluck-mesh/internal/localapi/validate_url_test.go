package localapi

import (
	"strings"
	"testing"
)

func TestValidateCoordinatorURL(t *testing.T) {
	t.Run("accepted URLs", func(t *testing.T) {
		cases := []struct {
			raw  string
			want string
		}{
			{"https://coord.trypotluck.ai", "https://coord.trypotluck.ai"},
			{"https://coord.trypotluck.ai/", "https://coord.trypotluck.ai"},
			{"https://coord.trypotluck.ai:8443", "https://coord.trypotluck.ai:8443"},
			{"http://127.0.0.1:8400", "http://127.0.0.1:8400"},
			{"http://localhost:8400", "http://localhost:8400"},
			{"http://localhost:8400/", "http://localhost:8400"},
			{"http://[::1]:8400", "http://[::1]:8400"},
		}
		for _, tc := range cases {
			t.Run(tc.raw, func(t *testing.T) {
				got, err := validateCoordinatorURL(tc.raw)
				if err != nil {
					t.Fatalf("validateCoordinatorURL(%q) unexpected error: %v", tc.raw, err)
				}
				if got != tc.want {
					t.Errorf("validateCoordinatorURL(%q) = %q, want %q", tc.raw, got, tc.want)
				}
			})
		}
	})

	t.Run("rejected URLs", func(t *testing.T) {
		cases := []struct {
			name        string
			raw         string
			wantContain string
		}{
			{"plaintext remote domain", "http://coord.trypotluck.ai", "https://"},
			{"plaintext LAN 192.168", "http://192.168.1.50:8400", "https://"},
			{"plaintext LAN 10.x", "http://10.0.0.5:8400", "https://"},
			{"plaintext wildcard 0.0.0.0", "http://0.0.0.0:8400", "https://"},
			{"plaintext loopback-prefix spoofing", "http://127.0.0.1.evil.com:8400", "https://"},
			{"plaintext userinfo spoofing", "http://localhost@evil.com:8400", "https://"},
			{"unsupported ftp scheme", "ftp://coord.trypotluck.ai", "https://"},
			{"empty string", "", "required"},
			{"scheme only no host", "https://", "host"},
			{"port only no hostname", "http://:8400", "host"},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				got, err := validateCoordinatorURL(tc.raw)
				if err == nil {
					t.Fatalf("validateCoordinatorURL(%q) = %q, want error containing %q", tc.raw, got, tc.wantContain)
				}
				if !strings.Contains(strings.ToLower(err.Error()), tc.wantContain) {
					t.Errorf("validateCoordinatorURL(%q) error = %q, want substring %q", tc.raw, err.Error(), tc.wantContain)
				}
			})
		}
	})
}
