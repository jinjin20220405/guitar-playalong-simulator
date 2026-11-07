# guitar-playalong-simulator 技能文件夹（v2.3.1）

把吉他谱转成可以离线打开的网页跟弹播放器。给 AI 看的说明在 `SKILL.md`，识谱规则在 `references/transcription.md`，数据格式与简写语法在 `references/format.md`。

## 常用命令

只需要 `python3`（标准库，Windows / Linux / macOS 通用），不用安装任何第三方库。在本文件夹里：

```bash
# 1. 一键预处理原谱图片（自动生成 _4000.png、带小节号和弦号标尺的分行裁图、六线谱预提取与 draft.score.json）
python3 scripts/gsh.py prep 原谱.png -o 曲名_转录/ --time 4/4

# 2. 检查 score.json（支持简写与完整格式，自动逐拍校验时值、指型冲突、占位符与大跳）
python3 scripts/gsh.py check examples/selftest.score.json

# 3. 检查吉他旋律和简谱是否一致（能发现读错的品位）
python3 scripts/gsh.py pitchcheck 曲名.score.json --part g2

# 4. 生成离线跟弹播放器 HTML（自动展开简写并嵌入图片）
python3 scripts/gsh.py build 曲名.score.json -i 曲名_转录/原谱_4000.png -o 曲名.html

# 5. （可选）将简写格式的 score.json 展开为完整 JSON 格式
python3 scripts/gsh.py expand 曲名.score.json -o 曲名_展开.score.json

# 6. 运行自动测试
python3 tests/test_gsh.py
```

扫描件如果倾斜，先运行扶正再运行 `prep`：

```bash
python3 scripts/gsh.py deskew 原页.png -o 正_p1.png
```

## 播放器操作

- 播放／暂停：按钮或空格键。“停止”回到起点；“从头播放”从起点重新开始。左右方向键跳到上一小节或下一小节。
- 速度：0.5～1.5 倍，只改快慢，不改音高。
- 选段：选起止位置（两端都包含），按“启用选段”；再按“循环”就反复练这一段。
- 全曲循环：顶部“全曲循环”按钮，取消选段并反复播放整首。
- 播放顺序：在“播放顺序”页把全曲分成几段（A、B、C……，每段写起止小节），再写顺序串，如 ABCBD、ABACBCD，按“按此顺序播放”即按此顺序演奏；选段、循环都以此为准，“恢复原谱顺序”回到数据里的顺序。同一段第二次出现算第 2 遍，有第二段歌词的显示第二段。设置存在本机浏览器里。
- 段落按钮：数据里写了 `sections` 的，顶部会出现段落按钮，点一下就选中这一段并循环；“全曲”取消选段。
- 重复的小节按“第 n 小节（第 p 遍）”区分，选段不会混淆。点谱面上任一小节，从那里开始播放。
- “原谱”页：按小节坐标把原谱逐行切开，宽屏自动分栏、一屏放完；当前小节标黄，竖线随拍子移动。“一屏显示”关掉后改为单栏放大，播放时自动滚动。
- 变调夹：可另选品位，伴奏和旋律一起移调，旁边显示实际发音的调。
- 每个声部可以单独静音、独奏、调音量。
- 界面语言：右上角选择，共九种。
- “歌词译文”页：按句输入或整段粘贴译文，显示在谱面歌词下方，播放时顶部显示当前一句。
- 速度、音量、静音、节拍器、预备拍、变调夹、语言会记在本机浏览器里，下次打开自动恢复。
- “导出”页可以把内嵌的工程数据存成 JSON，供修订后重新生成。
