package main

import (
	"context"
	"log/slog"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/UnderLotus/reverse1999-code-bot/internal/config"
	"github.com/UnderLotus/reverse1999-code-bot/internal/pipeline"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

var (
	version   = "dev"
	commit    = "unknown"
	buildTime = "unknown"
)

func main() {
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo})))

	cfg, err := config.Load()
	if err != nil {
		slog.Error("configuration error", "err", err)
		os.Exit(1)
	}

	slog.Info("startup identity",
		"version", version,
		"commit", commit,
		"build_time", buildTime,
		"bahamut_provider", cfg.BahamutFetchProvider,
	)

	st, err := store.Open(cfg.DBPath)
	if err != nil {
		slog.Error("failed to open database", "path", cfg.DBPath, "err", err)
		os.Exit(1)
	}
	defer st.Close()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	bot := pipeline.NewBot(cfg, st)
	bot.ProbeLLM(ctx)
	bot.RunStartupCheck(ctx)

	if !bot.RunCycle(ctx) {
		slog.Warn("initial cycle completed with warnings/errors; inspect pipeline_runs")
	}

	ticker := time.NewTicker(cfg.CycleInterval)
	defer ticker.Stop()
	slog.Info("scheduler started", "interval", cfg.CycleInterval)

	for {
		select {
		case <-ctx.Done():
			slog.Info("shutdown signal received; exiting")
			return
		case <-ticker.C:
			if !bot.RunCycle(ctx) {
				slog.Warn("cycle completed with warnings/errors; inspect pipeline_runs")
			}
		}
	}
}
