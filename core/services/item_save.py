"""「存一期节目」「存一篇信息文章」两个登记接口（docs/电脑端演进方案.md 决定 6、决定 7，C6 第 4 小批）。

手机上写好的一期节目、一篇信息文章，电脑收下后要用流水线自己的模板写文件、记进 manifest。
写法在 apps/summit2md/tracking.py（save_episode、save_item），不把流水线的渲染代码拖进 core/：
core/ 只定义接口，apps/summit2md/server.py 启动时把 tracking 现有的函数登记进来。
没登记就调用直接抛 NotRegistered，不悄悄走空。

core/remote_tasks.save_episode_item、save_track_item 经这里调。参数、返回值跟直接调 tracking 的一样。
实现要在真的写了文件的地方调 core/remote_tasks.wrote(kind)（新的一条 new，已有的补内容 edit）：
调用方按它发「笔记库变了」；已经有了、没写的不调，就不发（C7b）。
"""

from __future__ import annotations

from typing import Optional, Protocol

from core.services import Hook


class SaveEpisode(Protocol):
    """tracking.save_episode 的签名：写文字记录、单集笔记和整理稿，记进 manifest。返回给人看的一句话。"""

    def __call__(self, folder: str, entry: dict, summary: dict, paragraphs: list, lang: str, *,
                 speech: Optional[dict] = None, speakers: Optional[list] = None,
                 speaker_mode: Optional[str] = None) -> str: ...


class SaveTrackItem(Protocol):
    """tracking.save_item 的签名：笔记存进订阅文件夹、记进 manifest。返回给人看的一句话。"""

    def __call__(self, folder: str, entry: dict, summary: dict, rel: str, content: str, *,
                 images: Optional[dict] = None) -> str: ...


EPISODE: Hook[SaveEpisode] = Hook("存一期节目", "apps/summit2md/server.py")
TRACK_ITEM: Hook[SaveTrackItem] = Hook("存一篇信息文章", "apps/summit2md/server.py")


def register(*, save_episode: SaveEpisode, save_track_item: SaveTrackItem) -> None:
    EPISODE.register(save_episode)
    TRACK_ITEM.register(save_track_item)
