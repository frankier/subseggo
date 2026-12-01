// Thin wrapper around the YouTube IFrame Player API. The API's script only
// exposes a global YT object, so declare just the surface this viewer uses.
// The embed is created with controls=0; transport (play/pause, seek bar) is
// the viewer's own UI.

declare global {
  namespace YT {
    interface PlayerEvent {
      target: Player;
    }
    interface PlayerOptions {
      videoId?: string;
      playerVars?: Record<string, unknown>;
      events?: {
        onReady?: (event: PlayerEvent) => void;
        onStateChange?: (event: PlayerEvent) => void;
      };
    }
    class Player {
      constructor(element: HTMLElement | string, options: PlayerOptions);
      seekTo(seconds: number, allowSeekAhead: boolean): void;
      getCurrentTime(): number;
      getDuration(): number;
      playVideo(): void;
      pauseVideo(): void;
      getPlayerState(): number;
      loadVideoById(options: { videoId: string; startSeconds?: number }): void;
      unloadModule(module: string): void;
      destroy(): void;
    }
  }
  interface Window {
    YT?: typeof YT;
    onYouTubeIframeAPIReady?: () => void;
  }
}

export const PLAYER_STATE = { UNSTARTED: -1, ENDED: 0, PLAYING: 1, PAUSED: 2, BUFFERING: 3, CUED: 5 } as const;

export interface PlayerHandle {
  seekTo(seconds: number): void;
  getCurrentTime(): number;
  getDuration(): number;
  play(): void;
  pause(): void;
  getState(): number;
  loadVideo(videoId: string, startSeconds?: number): void;
}

let apiPromise: Promise<void> | null = null;

export function loadYouTubeApi(): Promise<void> {
  if (window.YT?.Player) return Promise.resolve();
  if (!apiPromise) {
    apiPromise = new Promise((resolve) => {
      const previous = window.onYouTubeIframeAPIReady;
      window.onYouTubeIframeAPIReady = () => {
        previous?.();
        resolve();
      };
      const tag = document.createElement('script');
      tag.src = 'https://www.youtube.com/iframe_api';
      tag.async = true;
      document.head.appendChild(tag);
    });
  }
  return apiPromise;
}

export interface PlayerHandlers {
  onReady?: (player: PlayerHandle) => void;
  onStateChange?: (state: number) => void;
}

export async function createPlayer(
  videoId: string,
  element: HTMLElement,
  handlers: PlayerHandlers,
): Promise<PlayerHandle> {
  await loadYouTubeApi();
  return new Promise((resolve) => {
    let handle: PlayerHandle;
    const player = new YT.Player(element, {
      videoId,
      playerVars: {
        controls: 0,        // no control bar
        rel: 0,             // no related-videos endscreen
        modestbranding: 1,  // minimal YouTube chrome
        disablekb: 1,       // no keyboard shortcuts
        fs: 0,              // no fullscreen button
        playsinline: 1,     // inline playback on iOS
        iv_load_policy: 3,  // no annotation cards
        cc_load_policy: 0,  // never show the video's own captions; the viewer renders transcript.json itself
      },
      events: {
        onReady: () => {
          // cc_load_policy=0 only hides captions at load; unload the captions
          // module entirely so manual and auto captions can never render.
          player.unloadModule('captions');
          handlers.onReady?.(handle);
          resolve(handle);
        },
        onStateChange: (event) => handlers.onStateChange?.(event.target.getPlayerState()),
      },
    });
    handle = {
      seekTo: (s) => player.seekTo(s, true),
      getCurrentTime: () => player.getCurrentTime(),
      getDuration: () => player.getDuration(),
      play: () => player.playVideo(),
      pause: () => player.pauseVideo(),
      getState: () => player.getPlayerState(),
      loadVideo: (v, t) => {
        player.loadVideoById({ videoId: v, startSeconds: t });
        // reloading a video can restore the captions module
        player.unloadModule('captions');
      },
    };
  });
}
