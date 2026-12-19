use std::{collections::HashSet, path::Path, sync::LazyLock};

use crate::components::{
    card::{CARD_RENDER_LIMIT, CardTileOptions, cardthumnail, paste_card_thumbnail_tile},
    normalize_master_list,
    profile_header::{PjskHeaderData, format_absolute_time, format_relative_time},
    ui::{get_pjsk_asset_resized, get_pjsk_event_banner, get_pjsk_music_jacket_cached, paste_round_image},
};
use crate::core::{RenderOutput, RenderRequestContext, Renderer, Result};
use crate::gfx::{
    GfxContext, RenderContextGfxExt, TextAnchor::*, draw_line, draw_rounded_rect, paste_rgba,
    paste_with_l_mask, resize_lanczos,
};
use async_trait::async_trait;
use image::{Rgba, RgbaImage};
use serde_json::Value;
use tokio::sync::Semaphore;

use crate::renderers::common::*;

pub(crate) struct Deck;

const WIDTH: i32 = 1040;
const PAD_X: i32 = 34;
const PAD_Y: i32 = 30;
const CARD_W: i32 = WIDTH - PAD_X * 2; // 972
const CARD_R: u32 = 22;

const HEADER_H: i32 = 110;
const META_H: i32 = 52;
const ROW_H: i32 = 160;
const ROW_H_UNREAD: i32 = 178;
const EMPTY_H: i32 = 100;
const FOOTER_H: i32 = 42;

const TILE_SZ: i32 = 84;
const TILE_STEP: i32 = 94;
const CARD_X0: i32 = PAD_X + 82;
const DIVIDER_VX: i32 = PAD_X + 572;
const METRIC_X0: i32 = DIVIDER_VX + 26;
const METRIC_X1: i32 = PAD_X + CARD_W - 30;

// 浅色主题固定色板（强化明暗对比以适配灰度检验）
const CARD_BG: [u8; 3] = [255, 255, 255];
const CARD_BORDER: [u8; 3] = [222, 226, 238];
const DIVIDER: [u8; 3] = [230, 234, 242];
const META_BG: [u8; 3] = [247, 248, 252];
const FOOTER_BG: [u8; 3] = [248, 250, 252];

const INK: [u8; 3] = [20, 28, 44];
const INK_2: [u8; 3] = [64, 76, 96];
const MUTED: [u8; 3] = [124, 138, 158];
const RANK_DIM: [u8; 3] = [132, 144, 162];
const SKILL: [u8; 3] = [118, 68, 208];
const BONUS: [u8; 3] = [192, 96, 18];
const POS: [u8; 3] = [18, 132, 62];
const POS_SOFT: [u8; 3] = [224, 246, 232];
const NEG: [u8; 3] = [198, 34, 42];
const NEG_SOFT: [u8; 3] = [253, 226, 228];

static ROW_LIMIT: LazyLock<Semaphore> = LazyLock::new(|| Semaphore::new(*CARD_RENDER_LIMIT));

#[derive(Clone, Copy)]
struct Theme {
    accent: [u8; 3],
    accent_soft: [u8; 3],
    accent_ink: [u8; 3],
    bg_top: [u8; 3],
    bg_bottom: [u8; 3],
    glow_a: [u8; 3],
    glow_b: [u8; 3],
}

fn attr_theme(attr: &str) -> Theme {
    match attr {
        "cool" => Theme {
            accent: [42, 102, 188],
            accent_soft: [224, 236, 252],
            accent_ink: [26, 72, 142],
            bg_top: [244, 249, 255],
            bg_bottom: [232, 241, 252],
            glow_a: [176, 214, 255],
            glow_b: [188, 224, 252],
        },
        "cute" => Theme {
            accent: [214, 58, 120],
            accent_soft: [250, 226, 236],
            accent_ink: [168, 30, 86],
            bg_top: [253, 245, 249],
            bg_bottom: [239, 243, 250],
            glow_a: [255, 200, 224],
            glow_b: [196, 214, 255],
        },
        "happy" => Theme {
            accent: [204, 100, 18],
            accent_soft: [252, 234, 214],
            accent_ink: [152, 66, 8],
            bg_top: [255, 249, 242],
            bg_bottom: [248, 240, 234],
            glow_a: [255, 214, 168],
            glow_b: [255, 198, 184],
        },
        "mysterious" => Theme {
            accent: [118, 62, 184],
            accent_soft: [238, 228, 252],
            accent_ink: [84, 34, 146],
            bg_top: [249, 245, 255],
            bg_bottom: [238, 240, 252],
            glow_a: [214, 188, 255],
            glow_b: [188, 210, 255],
        },
        "pure" => Theme {
            accent: [30, 140, 88],
            accent_soft: [222, 246, 232],
            accent_ink: [16, 102, 62],
            bg_top: [244, 252, 248],
            bg_bottom: [234, 246, 244],
            glow_a: [178, 236, 204],
            glow_b: [182, 224, 236],
        },
        _ => Theme {
            accent: [68, 82, 126],
            accent_soft: [232, 236, 246],
            accent_ink: [40, 52, 92],
            bg_top: [248, 249, 253],
            bg_bottom: [236, 240, 248],
            glow_a: [204, 216, 248],
            glow_b: [222, 208, 244],
        },
    }
}

fn mix_rgb(a: [u8; 3], b: [u8; 3], t: f32) -> [u8; 3] {
    let t = t.clamp(0.0, 1.0);
    [
        (f32::from(a[0]) * (1.0 - t) + f32::from(b[0]) * t).round() as u8,
        (f32::from(a[1]) * (1.0 - t) + f32::from(b[1]) * t).round() as u8,
        (f32::from(a[2]) * (1.0 - t) + f32::from(b[2]) * t).round() as u8,
    ]
}

fn fmt_int(n: i64) -> String {
    let neg = n < 0;
    let digits = n.unsigned_abs().to_string();
    let len = digits.len();
    let mut out = String::with_capacity(len + len / 3 + usize::from(neg));
    if neg {
        out.push('-');
    }
    for (i, ch) in digits.chars().enumerate() {
        if i > 0 && (len - i) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

fn fmt_signed_int(n: i64) -> String {
    if n > 0 {
        format!("+{}", fmt_int(n))
    } else {
        fmt_int(n)
    }
}

fn row_has_unread(deck: &Value) -> bool {
    rows(&deck["cards"]).iter().take(5).any(|card| {
        card["episode1_read"].as_bool() == Some(false)
            || card["episode2_read"].as_bool() == Some(false)
    })
}

fn deck_row_height(deck: &Value) -> i32 {
    if row_has_unread(deck) {
        ROW_H_UNREAD
    } else {
        ROW_H
    }
}

fn tint_icon_from_luminance(src: &RgbaImage, color: [u8; 3]) -> RgbaImage {
    RgbaImage::from_fn(src.width(), src.height(), |x, y| {
        let px = src.get_pixel(x, y);
        if px[3] == 0 {
            return Rgba([0, 0, 0, 0]);
        }
        let gray = 0.299 * f32::from(px[0]) + 0.587 * f32::from(px[1]) + 0.114 * f32::from(px[2]);
        let inv = ((240.0 - gray) * 1.4).clamp(0.0, 255.0) as u8;
        Rgba([color[0], color[1], color[2], px[3].min(inv)])
    })
}

fn target_column(target: &str, mode: Mode<'_>) -> usize {
    if mode.bonus() {
        return 0;
    }
    match target {
        "power" => 1,
        "bonus" => 2,
        "skill" => 3,
        _ => 0,
    }
}

fn visible_column_indices(target: &str, mode: Mode<'_>) -> Vec<usize> {
    let labels = mode.labels();
    let primary = target_column(target, mode);
    let mut order = Vec::with_capacity(5);
    if !labels[primary].is_empty() {
        order.push(primary);
    }
    for (idx, label) in labels.iter().enumerate() {
        if idx != primary && !label.is_empty() {
            order.push(idx);
        }
    }
    order
}

#[derive(Clone, Copy)]
struct Mode<'a>(&'a str);

impl Mode<'_> {
    fn bonus(self) -> bool {
        matches!(self.0, "bonus" | "wl_bonus")
    }
    fn challenge(self) -> bool {
        matches!(self.0, "challenge" | "challenge_all")
    }
    fn score(self) -> bool {
        self.challenge() || self.0 == "no_event"
    }

    fn labels(self) -> [&'static str; 5] {
        if self.bonus() {
            ["加成", "", "", "", ""]
        } else if self.score() {
            ["分数", "综合力", "", "实效", ""]
        } else {
            ["PT", "综合力", "加成", "实效", "歌曲分"]
        }
    }

    fn title(self) -> &'static str {
        match self.0 {
            "event" => "活动组卡",
            "wl" => "WL活动组卡",
            "wl_fake" => "WL模拟组卡",
            "unit_attr" => "模拟活动组卡",
            "custom_event" => "自定义混活组卡",
            "no_event" => "长草组卡",
            "challenge" => "挑战组卡",
            "challenge_all" => "挑战组卡(全角色)",
            "bonus" => "加成组卡",
            "wl_bonus" => "WL加成组卡",
            _ => "组卡",
        }
    }
}

#[derive(Clone)]
struct MetricCell {
    label: String,
    value: String,
    delta: Option<(String, bool)>,
}

fn metric_value_for(col_idx: usize, deck: &Value, mode: Mode<'_>) -> (String, String) {
    let score = number(&deck["score"]);
    let total_power = number(&deck["total_power"]);
    let bonus = decimal(&deck["event_bonus_rate"]);
    let skill = decimal(&deck["multi_live_score_up"]);
    let live = number(&deck["live_score"]);
    let labels = mode.labels();
    match col_idx {
        0 if mode.bonus() => ("加成".to_owned(), format!("{bonus:.1}%")),
        0 => (labels[0].to_owned(), fmt_int(score)),
        1 => ("综合力".to_owned(), fmt_int(total_power)),
        2 => ("加成".to_owned(), format!("{bonus:.1}%")),
        3 => ("实效".to_owned(), format!("{skill:.1}%")),
        _ => ("歌曲分".to_owned(), fmt_int(live)),
    }
}

fn metric_delta_for(col_idx: usize, deck: &Value, top: &Value, mode: Mode<'_>) -> Option<(String, bool)> {
    match col_idx {
        0 if mode.bonus() => {
            let d = decimal(&deck["event_bonus_rate"]) - decimal(&top["event_bonus_rate"]);
            (d.abs() >= 0.05).then(|| (format!("{d:+.1}%"), d > 0.0))
        }
        0 => {
            let d = number(&deck["score"]) - number(&top["score"]);
            (d != 0).then(|| (fmt_signed_int(d), d > 0))
        }
        1 => {
            let d = number(&deck["total_power"]) - number(&top["total_power"]);
            (d != 0).then(|| (fmt_signed_int(d), d > 0))
        }
        2 => {
            let d = decimal(&deck["event_bonus_rate"]) - decimal(&top["event_bonus_rate"]);
            (d.abs() >= 0.05).then(|| (format!("{d:+.1}%"), d > 0.0))
        }
        3 => {
            let d = decimal(&deck["multi_live_score_up"]) - decimal(&top["multi_live_score_up"]);
            (d.abs() >= 0.05).then(|| (format!("{d:+.1}%"), d > 0.0))
        }
        _ => {
            let d = number(&deck["live_score"]) - number(&top["live_score"]);
            (d != 0).then(|| (fmt_signed_int(d), d > 0))
        }
    }
}

fn deck_column_visible(col_idx: usize, deck: &Value, mode: Mode<'_>) -> bool {
    match col_idx {
        0 => true,
        1 => !mode.bonus(),
        2 => !mode.score() && !mode.bonus() && decimal(&deck["event_bonus_rate"]) > 0.0,
        3 => decimal(&deck["multi_live_score_up"]) > 0.0,
        _ => !mode.score() && number(&deck["live_score"]) > 0,
    }
}

#[async_trait]
impl Renderer for Deck {
    fn name(&self) -> &'static str {
        "deck"
    }

    async fn render(&self, ctx: &RenderRequestContext, payload: Value) -> Result<RenderOutput> {
        let gfx = ctx.gfx()?;
        let paths = &ctx.app.paths;
        let server = number(&payload["pjsk_type"]) as i32;
        let store = &ctx.app.master_data;
        let cards = store.load_master_data("cards.json", server)?;
        let assets = card_assets(&cards);
        let options = &payload["options"];
        let additional = &payload["additional"];
        let event_id = number(&options["event_id"]);
        let (unit, attr) = event_filters(ctx, server, event_id, options, additional);
        let theme = attr_theme(&attr);
        let decks = rows(&payload["result_decks"]);

        let row_heights: Vec<i32> = decks.iter().map(deck_row_height).collect();
        let rows_total_h = if decks.is_empty() {
            EMPTY_H
        } else {
            row_heights.iter().sum()
        };
        let card_h = HEADER_H + META_H + rows_total_h + FOOTER_H;
        let height = card_h + PAD_Y * 2;
        let h = height as f32;

        let mut image = make_style_gradient_bg(
            (WIDTH as u32, height as u32),
            theme.bg_top,
            theme.bg_bottom,
            &[
                SoftGlow {
                    center: (WIDTH as f32 * 0.14, h * 0.08),
                    radii: (380.0, 260.0),
                    color: rgba(theme.glow_a, 90),
                },
                SoftGlow {
                    center: (WIDTH as f32 * 0.88, h * 0.90),
                    radii: (400.0, 270.0),
                    color: rgba(theme.glow_b, 80),
                },
            ],
        );

        let profile = &payload["profile_data"];
        let header = PjskHeaderData {
            is_private: payload["is_private"] == true,
            user_decks: rows(&profile["userDecks"]).iter().map(number).collect(),
            user_profile_honors: rows(&profile["userProfileHonors"]).to_vec(),
            user_honor_missions: rows(&profile["userHonorMissions"]).to_vec(),
            ..PjskHeaderData::from_payload(profile)
        };

        let avatar = if let Some(asset) = header
            .user_decks
            .first()
            .and_then(|id| assets.get(id))
            .filter(|name| !name.is_empty())
        {
            let suffix = if header.special_training.first().copied().unwrap_or(false) {
                "after_training"
            } else {
                "normal"
            };
            get_pjsk_asset_resized(
                ctx,
                "startapp/thumbnail/chara",
                &format!("{asset}_{suffix}.png"),
                server,
                None,
            )
            .await
            .ok()
            .flatten()
        } else {
            None
        };

        let music_id = options
            .get("music_id")
            .filter(|id| !id.is_null())
            .map_or(10000, number);
        let (cover, music_title, is_random_music) = if music_id == 10000 {
            let icon = gfx
                .cache
                .open_pjsk_image(paths.static_dir.join("pics/rt.png"), Some((24, 24)))
                .ok()
                .map(|img| tint_icon_from_luminance(&img, [45, 55, 72]));
            (icon, "おまかせ".to_owned(), true)
        } else {
            let cover =
                get_pjsk_music_jacket_cached(ctx, music_id, server, Some((28, 28)), None, true)
                    .await
                    .ok()
                    .flatten();
            let music = store.master_data_by_id("musics.json", server, "id")?;
            let title = music
                .get(&music_id.to_string())
                .and_then(|row| row["title"].as_str())
                .map_or_else(|| format!("ID:{music_id}"), str::to_owned);
            (cover, title, false)
        };

        let (banner, event_name) = if event_id != 0
            && matches!(string(&payload["recommend_type"]), "event" | "wl" | "bonus" | "wl_bonus")
        {
            get_pjsk_event_banner(ctx, server, event_id).await
        } else {
            (None, String::new())
        };
        let wl_id = number(&options["world_bloom_character_id"]);
        let wl_icon = character_portrait(&gfx, &paths.static_dir, wl_id);

        let tasks: Vec<_> = decks
            .iter()
            .map(|deck| {
                let ctx = ctx.clone();
                let cards = cards.clone();
                let deck = deck.clone();
                async move {
                    let _permit = ROW_LIMIT.acquire().await.expect("deck semaphore is open");
                    let tasks: Vec<_> = rows(&deck["cards"])
                        .iter()
                        .take(5)
                        .map(|row| {
                            let (id, trained) = (
                                number(&row["card_id"]),
                                row["default_image"] == "special_training",
                            );
                            let ctx = ctx.clone();
                            let cards = cards.clone();
                            async move {
                                cardthumnail(&ctx, id, trained, Some(&cards), false, false, server)
                                    .await
                                    .ok()
                                    .flatten()
                            }
                        })
                        .collect();
                    load_ordered(tasks, 5).await
                }
            })
            .collect();
        let thumbnails = load_ordered(tasks, *CARD_RENDER_LIMIT)
            .await?
            .into_iter()
            .collect::<Result<Vec<_>>>()?;

        let static_dir = paths.static_dir.clone();
        render_jpeg(gfx, 88, true, move |gfx| {
            let mode = Mode(string(&payload["recommend_type"]));
            let options = &payload["options"];
            let additional = &payload["additional"];
            let decks = rows(&payload["result_decks"]);

            let cx0 = PAD_X;
            let cy0 = PAD_Y;
            let cx1 = PAD_X + CARD_W;
            let cy1 = PAD_Y + card_h;
            let my0 = cy0 + HEADER_H;
            let ry_start = my0 + META_H;
            let fy0 = ry_start + rows_total_h;

            // 外层柔和阴影
            let shadow = gfx
                .cache
                .get_soft_shadow((CARD_W as u32, card_h as u32), CARD_R, 26, 18, [15, 23, 42]);
            paste_rgba(&mut image, &shadow, cx0 - 1, cy0 + 8);

            // 构建主卡片底层（精确圆角裁剪顶部色条、信息栏、TOP1底色、页脚与分割线）
            let mut card_layer = RgbaImage::from_pixel(CARD_W as u32, card_h as u32, rgba(CARD_BG, 250));
            let top_tint = mix_rgb(theme.accent, CARD_BG, 0.945);
            let footer_local_y = HEADER_H + META_H + rows_total_h;

            fill_rect(&mut card_layer, (0, 0, CARD_W, 4), rgba(theme.accent, 255));
            fill_rect(
                &mut card_layer,
                (0, HEADER_H, CARD_W, HEADER_H + META_H),
                rgba(META_BG, 255),
            );
            if !decks.is_empty() {
                let r1_y = HEADER_H + META_H;
                let r1_h = row_heights[0];
                fill_rect(&mut card_layer, (0, r1_y, CARD_W, r1_y + r1_h), rgba(top_tint, 255));
                draw_rounded_rect(
                    &mut card_layer,
                    (10.0, (r1_y + 20) as f32, 15.0, (r1_y + r1_h - 20) as f32),
                    2.5,
                    Some(rgba(theme.accent, 255)),
                    None,
                );
            }
            fill_rect(
                &mut card_layer,
                (0, footer_local_y, CARD_W, card_h),
                rgba(FOOTER_BG, 255),
            );

            // 1px 内部分割线
            let div_col = rgba(DIVIDER, 255);
            draw_line(&mut card_layer, (0.0, HEADER_H as f32), (CARD_W as f32, HEADER_H as f32), div_col, 1.0);
            draw_line(
                &mut card_layer,
                (0.0, (HEADER_H + META_H) as f32),
                (CARD_W as f32, (HEADER_H + META_H) as f32),
                div_col,
                1.0,
            );
            if decks.len() > 1 {
                let mut acc_y = HEADER_H + META_H;
                for &rh in &row_heights[..row_heights.len() - 1] {
                    acc_y += rh;
                    draw_line(
                        &mut card_layer,
                        (28.0, acc_y as f32),
                        ((CARD_W - 28) as f32, acc_y as f32),
                        div_col,
                        1.0,
                    );
                }
            }
            draw_line(
                &mut card_layer,
                (0.0, footer_local_y as f32),
                (CARD_W as f32, footer_local_y as f32),
                div_col,
                1.0,
            );

            let card_mask = gfx
                .cache
                .get_rounded_rect_mask((CARD_W as u32, card_h as u32), CARD_R);
            paste_with_l_mask(&mut image, &card_layer, &card_mask, cx0, cy0);
            draw_rounded_rect(
                &mut image,
                (cx0 as f32 + 0.5, cy0 as f32 + 0.5, cx1 as f32 - 0.5, cy1 as f32 - 0.5),
                CARD_R as f32,
                None,
                Some((rgba(CARD_BORDER, 255), 1.0)),
            );

            // ===== 1. 紧凑头部 =====
            let lx = cx0 + 30;
            let av_sz = 64;
            let av_y = cy0 + (HEADER_H - av_sz) / 2 + 2;
            if let Some(av) = avatar {
                paste_round_image(&gfx.cache, &mut image, &av, (lx, av_y), (av_sz as u32, av_sz as u32), 14);
            } else {
                draw_rounded_rect(
                    &mut image,
                    (lx as f32, av_y as f32, (lx + av_sz) as f32, (av_y + av_sz) as f32),
                    14.0,
                    Some(rgba(theme.accent_soft, 255)),
                    None,
                );
                label(gfx, &mut image, (lx + av_sz / 2, av_y + av_sz / 2), "PJSK", (RODIN, 14.0, theme.accent_ink, Mm));
            }
            draw_rounded_rect(
                &mut image,
                (lx as f32 + 0.5, av_y as f32 + 0.5, (lx + av_sz) as f32 - 0.5, (av_y + av_sz) as f32 - 0.5),
                14.0,
                None,
                Some((rgba(CARD_BORDER, 255), 1.0)),
            );

            // 右侧活动横幅与标题
            let has_event_block = event_id != 0 && (banner.is_some() || !event_name.is_empty());
            let mut right_limit = cx1 - 30;
            if has_event_block {
                let mut ex = cx1 - 30;
                if let Some(bn) = banner {
                    let bw = 192_u32;
                    let bh = ((bw as f32 * bn.height() as f32 / bn.width().max(1) as f32).round() as u32)
                        .clamp(40, 74);
                    let bx = cx1 - 30 - bw as i32;
                    let by = cy0 + (HEADER_H - bh as i32) / 2 + 2;
                    paste_round_image(&gfx.cache, &mut image, &bn, (bx, by), (bw, bh), 10);
                    draw_rounded_rect(
                        &mut image,
                        (bx as f32 + 0.5, by as f32 + 0.5, (bx + bw as i32) as f32 - 0.5, (by + bh as i32) as f32 - 0.5),
                        10.0,
                        None,
                        Some((rgba(CARD_BORDER, 255), 1.0)),
                    );
                    ex = bx - 16;
                }
                let ev_tag = format!("EVENT #{event_id}");
                label(gfx, &mut image, (ex, cy0 + 37), &ev_tag, (RODIN, 13.0, theme.accent, Ra));
                let ev_w = gfx.fonts.measure_text(RODIN, 13.0, &ev_tag).0 as i32;
                let max_ev_name_w = (ex - (lx + av_sz + 18) - 220).max(90) as f32;
                let ev_name = fit_text(&gfx.fonts, &event_name, MEDIUM, 13.5, max_ev_name_w);
                let ev_name_w = gfx.fonts.measure_text(MEDIUM, 13.5, &ev_name).0 as i32;
                if !ev_name.is_empty() {
                    label(gfx, &mut image, (ex, cy0 + 59), &ev_name, (MEDIUM, 13.5, INK_2, Ra));
                }
                right_limit = ex - ev_w.max(ev_name_w) - 24;
            }

            let tx = lx + av_sz + 18;
            let name_max_w = (right_limit - tx).max(120) as f32;
            let display_name = fit_text(&gfx.fonts, &header.name, BOLD, 23.0, name_max_w);
            label(gfx, &mut image, (tx, cy0 + 27), &display_name, (BOLD, 23.0, INK, La));

            let id_text = if header.is_private {
                "保密".to_owned()
            } else if header.userid.is_empty() {
                "-".to_owned()
            } else {
                header.userid.clone()
            };
            let mut meta_parts = vec![format!("Rank {}", header.rank), format!("ID {id_text}")];
            if let Some(ts) = header.suite_update_time.as_ref() {
                let rel = format_relative_time(ts);
                let abs = format_absolute_time(ts);
                if rel != "未知" {
                    meta_parts.push(format!("数据更新 {rel} ({abs})"));
                }
            }
            let meta_line = fit_text(&gfx.fonts, &meta_parts.join("   ·   "), MEDIUM, 12.0, name_max_w);
            label(gfx, &mut image, (tx, cy0 + 62), &meta_line, (MEDIUM, 12.0, MUTED, La));

            // ===== 2. 信息元条（模式 / 曲目 / 难度 / 乐队与属性） =====
            let mid_y = my0 + META_H / 2;
            let mut mx = cx0 + 30;

            let mode_title = mode.title();
            label(gfx, &mut image, (mx, mid_y), mode_title, (BOLD, 15.5, INK, Lm));
            mx += gfx.fonts.measure_text(BOLD, 15.5, mode_title).0 as i32 + 10;

            let live_label = match options["live_type"].as_str().unwrap_or("multi") {
                "multi" => "·  多人模式",
                "solo" => "·  单人模式",
                "auto" => "·  AUTO",
                _ => "",
            };
            if !live_label.is_empty() {
                label(gfx, &mut image, (mx, mid_y), live_label, (MEDIUM, 13.5, INK_2, Lm));
                mx += gfx.fonts.measure_text(MEDIUM, 13.5, live_label).0 as i32 + 18;
            } else {
                mx += 8;
            }

            draw_line(
                &mut image,
                (mx as f32, (mid_y - 9) as f32),
                (mx as f32, (mid_y + 9) as f32),
                div_col,
                1.0,
            );
            mx += 18;

            // 乐队与属性图标（先算右侧占用宽度避免与曲名重叠）
            let mut rx = cx1 - 30;
            if !attr.is_empty() && attr.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
                && let Ok(icon) = gfx
                    .cache
                    .open_pjsk_image(static_dir.join(format!("chara/icon_attribute_{attr}.png")), None)
            {
                let icon = resize_lanczos(&icon, 26, 26);
                rx -= 26;
                paste_rgba(&mut image, &icon, rx, mid_y - 13);
                rx -= 14;
            }
            if !unit.is_empty() && unit.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
                && let Ok(logo) = gfx
                    .cache
                    .open_pjsk_image(static_dir.join(format!("pics/logo_{unit}.png")), None)
            {
                let lh = 32_u32;
                let lw = ((logo.width() as f32 * lh as f32 / logo.height().max(1) as f32).round() as u32)
                    .clamp(24, 110);
                let logo = resize_lanczos(&logo, lw, lh);
                rx -= lw as i32;
                paste_rgba(&mut image, &logo, rx, mid_y - lh as i32 / 2);
                rx -= 14;
            }
            let filter_tags: Vec<String> = ["unit_filter", "attr_filter"]
                .into_iter()
                .map(|key| string(&additional[key]))
                .filter(|v| !v.is_empty())
                .map(|v| format!("仅{v}"))
                .collect();
            for tag in filter_tags.iter().rev() {
                let tw = gfx.fonts.measure_text(MEDIUM, 11.5, tag).0 as i32 + 14;
                if rx - tw < mx + 120 {
                    break;
                }
                rx -= tw;
                draw_rounded_rect(
                    &mut image,
                    (rx as f32, (mid_y - 11) as f32, (rx + tw) as f32, (mid_y + 11) as f32),
                    6.0,
                    Some(rgba(theme.accent_soft, 255)),
                    None,
                );
                label(gfx, &mut image, (rx + tw / 2, mid_y), tag, (MEDIUM, 11.5, theme.accent_ink, Mm));
                rx -= 8;
            }

            // 曲目封面 + 曲名 + 难度标签
            if let Some(cv) = cover {
                if is_random_music {
                    paste_rgba(&mut image, &cv, mx, mid_y - 12);
                    mx += 32;
                } else {
                    paste_round_image(&gfx.cache, &mut image, &cv, (mx, mid_y - 14), (28, 28), 6);
                    draw_rounded_rect(
                        &mut image,
                        (mx as f32 + 0.5, (mid_y - 14) as f32 + 0.5, (mx + 28) as f32 - 0.5, (mid_y + 14) as f32 - 0.5),
                        6.0,
                        None,
                        Some((rgba(CARD_BORDER, 255), 1.0)),
                    );
                    mx += 36;
                }
            }

            let target = options["target"].as_str().unwrap_or("score");
            let diff = options["music_diff"].as_str().unwrap_or("master");
            let diff_raw = DIFFICULTIES
                .iter()
                .find(|(name, _)| *name == diff)
                .map_or([100; 3], |&(_, color)| color);
            let diff_bg = mix_rgb(diff_raw, [255; 3], 0.86);
            let diff_fg = mix_rgb(diff_raw, [20, 20, 32], 0.35);
            let diff_upper = diff.to_uppercase();
            let diff_pw = gfx.fonts.measure_text(RODIN, 10.5, &diff_upper).0 as i32 + 16;
            let missing = string(&options["music_diff_missing"]);
            let missing_text = if !missing.is_empty() {
                format!("⚠无{}难度", missing.to_uppercase())
            } else {
                String::new()
            };
            let missing_w = if missing_text.is_empty() {
                0
            } else {
                gfx.fonts.measure_text(MEDIUM, 11.5, &missing_text).0 as i32 + 10
            };
            let wl_reserve = if wl_id != 0 { 118 } else { 0 };
            let max_title_w = (rx - mx - diff_pw - missing_w - wl_reserve - 20).max(80) as f32;
            let fitted_title = fit_text(&gfx.fonts, &music_title, MEDIUM, 14.0, max_title_w);
            label(gfx, &mut image, (mx, mid_y), &fitted_title, (MEDIUM, 14.0, INK, Lm));
            mx += gfx.fonts.measure_text(MEDIUM, 14.0, &fitted_title).0 as i32 + 10;

            draw_rounded_rect(
                &mut image,
                (mx as f32, (mid_y - 10) as f32, (mx + diff_pw) as f32, (mid_y + 10) as f32),
                6.0,
                Some(rgba(diff_bg, 255)),
                None,
            );
            label(
                gfx,
                &mut image,
                (mx + diff_pw / 2, mid_y),
                &diff_upper,
                (RODIN, 10.5, diff_fg, Mm),
            );
            mx += diff_pw + 10;

            if !missing_text.is_empty() {
                label(gfx, &mut image, (mx, mid_y), &missing_text, (MEDIUM, 11.5, NEG, Lm));
                mx += missing_w;
            }

            if wl_id != 0 {
                let chapter = number(&options["world_bloom_chapter_no"]);
                let ch_text = if chapter > 0 {
                    format!("第{chapter}章")
                } else {
                    "WL单榜".to_owned()
                };
                let ch_w = gfx.fonts.measure_text(MEDIUM, 11.5, &ch_text).0 as i32;
                let chip_w = 34 + ch_w + 10;
                if mx + chip_w <= rx {
                    draw_rounded_rect(
                        &mut image,
                        (mx as f32, (mid_y - 14) as f32, (mx + chip_w) as f32, (mid_y + 14) as f32),
                        14.0,
                        Some(rgba(theme.accent_soft, 255)),
                        None,
                    );
                    if let Some(icon) = wl_icon {
                        let icon = resize_lanczos(&icon, 24, 24);
                        paste_rgba(&mut image, &icon, mx + 3, mid_y - 12);
                    }
                    label(gfx, &mut image, (mx + 32, mid_y), &ch_text, (MEDIUM, 11.5, theme.accent_ink, Lm));
                }
            }

            // ===== 3. 卡组推荐行 =====
            if decks.is_empty() {
                label(
                    gfx,
                    &mut image,
                    (cx0 + CARD_W / 2, ry_start + EMPTY_H / 2),
                    "未找到符合条件的卡组",
                    (BOLD, 19.0, NEG, Mm),
                );
            } else {
                let first_deck = decks.first();
                let mut cur_y = ry_start;
                for (i, (deck, thumbs)) in decks.iter().zip(thumbnails).enumerate() {
                    let rh = row_heights[i];
                    draw_row(
                        gfx,
                        &static_dir,
                        &mut image,
                        i,
                        cur_y,
                        rh,
                        deck,
                        first_deck,
                        &thumbs,
                        mode,
                        target,
                        additional,
                        theme,
                    );
                    cur_y += rh;
                }
            }

            // ===== 4. 页脚 =====
            let fmid = fy0 + FOOTER_H / 2;
            let timing: Vec<_> = payload["cost_times"]
                .as_object()
                .into_iter()
                .flatten()
                .map(|(alg, cost)| {
                    let name = match alg.as_str() {
                        "allium" => "Allium (进程内)".into(),
                        "http" => "Allium (HTTP)".into(),
                        "dfs" => "暴力搜索".into(),
                        "sa" => "模拟退火".into(),
                        "ga" => "遗传算法".into(),
                        _ => alg.to_uppercase(),
                    };
                    let cost = decimal(cost);
                    if cost < 1.0 {
                        format!("{name} · {:.0}ms", cost * 1000.0)
                    } else {
                        format!("{name} · {cost:.2}s")
                    }
                })
                .collect();
            let mut footer_parts = Vec::new();
            if !timing.is_empty() {
                footer_parts.push(timing.join("  "));
            }
            footer_parts.push("结果仅供参考，请以实际游戏内数据为准".to_owned());
            label(
                gfx,
                &mut image,
                (cx0 + 30, fmid),
                &footer_parts.join("   ·   "),
                (MEDIUM, 11.5, MUTED, Lm),
            );
            label(gfx, &mut image, (cx1 - 30, fmid), "KNDBOT", (RODIN, 11.0, MUTED, Rm));

            image
        })
        .await
    }
}

fn fill_rect(image: &mut RgbaImage, (x0, y0, x1, y1): (i32, i32, i32, i32), color: Rgba<u8>) {
    let x0 = x0.max(0) as u32;
    let y0 = y0.max(0) as u32;
    let x1 = (x1.max(0) as u32).min(image.width());
    let y1 = (y1.max(0) as u32).min(image.height());
    for y in y0..y1 {
        for x in x0..x1 {
            image.put_pixel(x, y, color);
        }
    }
}

fn event_filters(
    ctx: &RenderRequestContext,
    server: i32,
    id: i64,
    options: &Value,
    additional: &Value,
) -> (String, String) {
    let explicit = |event: &str, filter: &str| {
        [&options[event], &options[filter], &additional[filter]]
            .into_iter()
            .map(string)
            .map(str::trim)
            .find(|value| !value.is_empty())
            .unwrap_or_default()
            .to_owned()
    };
    let mut unit = explicit("event_unit", "unit_filter");
    let mut attr = explicit("event_attr", "attr_filter");
    let store = &ctx.app.master_data;
    if id != 0
        && (unit.is_empty() || attr.is_empty())
        && let Ok(bonuses) = store.load_master_data("eventDeckBonuses.json", server)
    {
        let bonuses: Vec<_> = normalize_master_list(&bonuses)
            .into_iter()
            .filter(|row| number(&row["eventId"]) == id)
            .collect();
        if attr.is_empty() {
            let attrs: HashSet<_> = bonuses
                .iter()
                .map(|row| string(&row["cardAttr"]))
                .filter(|value| !value.is_empty())
                .collect();
            if attrs.len() == 1 {
                attr = attrs.into_iter().next().unwrap().to_owned();
            }
        }
        if unit.is_empty()
            && let Ok(units) = store.master_data_by_id("gameCharacterUnits.json", server, "id")
        {
            let matches: HashSet<_> = bonuses
                .iter()
                .filter_map(|row| units.get(&number(&row["gameCharacterUnitId"]).to_string()))
                .map(|row| string(&row["unit"]))
                .filter(|value| !value.is_empty())
                .collect();
            if matches.len() == 1 {
                unit = matches.into_iter().next().unwrap().to_owned();
            }
        }
    }
    (unit, attr)
}

#[allow(clippy::too_many_arguments)]
fn draw_row(
    gfx: &GfxContext,
    static_dir: &Path,
    image: &mut RgbaImage,
    i: usize,
    ry0: i32,
    rh: i32,
    deck: &Value,
    first_deck: Option<&Value>,
    thumbs: &[Option<RgbaImage>],
    mode: Mode<'_>,
    target: &str,
    additional: &Value,
    theme: Theme,
) {
    let is_top = i == 0;

    // 排名列
    let rk_cx = PAD_X + 48;
    let rk_cy = ry0 + 62;
    if is_top {
        draw_rounded_rect(
            image,
            ((rk_cx - 17) as f32, (rk_cy - 14) as f32, (rk_cx + 17) as f32, (rk_cy + 14) as f32),
            8.0,
            Some(rgba(theme.accent, 255)),
            None,
        );
        label(gfx, image, (rk_cx, rk_cy), "#1", (RODIN, 13.0, [255; 3], Mm));
    } else {
        label(
            gfx,
            image,
            (rk_cx, rk_cy),
            &format!("#{}", i + 1),
            (RODIN, 15.0, RANK_DIM, Mm),
        );
    }

    // 5张卡面缩略图 + 右上角黑色 card_id 角标 + 下方精简两行文字
    let placeholder = RgbaImage::from_pixel(TILE_SZ as u32, TILE_SZ as u32, rgba([220, 224, 234], 255));
    let card_y = ry0 + 20;
    for (index, (card, thumb)) in rows(&deck["cards"]).iter().take(5).zip(thumbs).enumerate() {
        let tx = CARD_X0 + index as i32 * TILE_STEP;
        paste_card_thumbnail_tile(
            gfx,
            static_dir,
            image,
            thumb.as_ref().unwrap_or(&placeholder),
            (tx, card_y),
            CardTileOptions {
                size: TILE_SZ as u32,
                master_rank: if thumb.is_some() {
                    number(&card["master_rank"])
                } else {
                    0
                },
                card_id: 0, // 禁用组件默认左上白底角标，改用右上角经典黑底角标
                ..Default::default()
            },
        );

        // 右上角经典黑色圆角 card_id 角标
        let id = number(&card["card_id"]).to_string();
        let tw_id = gfx.fonts.measure_text(RODIN, 9.5, &id).0 as i32;
        let pill_w = tw_id + 9;
        let pill_h = 15;
        let px0 = tx + TILE_SZ - pill_w - 4;
        let py0 = card_y + 4;
        draw_rounded_rect(
            image,
            (px0 as f32, py0 as f32, (px0 + pill_w) as f32, (py0 + pill_h) as f32),
            4.0,
            Some(rgba([15, 23, 42], 205)),
            None,
        );
        label(
            gfx,
            image,
            (px0 + pill_w / 2, py0 + pill_h / 2),
            &id,
            (RODIN, 9.5, [255; 3], Mm),
        );

        // 第1行：技能等级 + 技能数值
        let y_r1 = card_y + TILE_SZ + 9;
        let skill_lv = number(&card["skill_level"]);
        if skill_lv > 0 {
            label(
                gfx,
                image,
                (tx, y_r1),
                &format!("SLv.{skill_lv}"),
                (BOLD, 11.5, INK, La),
            );
        }
        if decimal(&card["skill_score_up"]) > 0.0 {
            label(
                gfx,
                image,
                (tx + TILE_SZ, y_r1),
                &format!("+{}", card["skill_score_up"]),
                (RODIN, 11.0, SKILL, Ra),
            );
        }

        // 第2行：卡牌等级 + 活动加成
        let y_r2 = card_y + TILE_SZ + 27;
        let card_lv = number(&card["level"]);
        if card_lv > 0 {
            label(gfx, image, (tx, y_r2), &format!("Lv.{card_lv}"), (MEDIUM, 11.0, MUTED, La));
        }
        let card_bonus = decimal(&card["event_bonus"]);
        if card_bonus > 0.0 {
            let bonus_text = if (card_bonus - card_bonus.round()).abs() < 0.05 {
                format!("+{card_bonus:.0}%")
            } else {
                format!("+{card_bonus:.1}%")
            };
            label(gfx, image, (tx + TILE_SZ, y_r2), &bonus_text, (RODIN, 10.5, BONUS, Ra));
        }

        // 仅在前篇/后篇明确未读时显示紧凑提醒角标
        let ep1_unread = card["episode1_read"].as_bool() == Some(false);
        let ep2_unread = card["episode2_read"].as_bool() == Some(false);
        if ep1_unread || ep2_unread {
            let badge_y = card_y + TILE_SZ + 46;
            let text = match (ep1_unread, ep2_unread) {
                (true, true) => "前后篇未读",
                (true, false) => "前篇未读",
                (false, true) => "后篇未读",
                (false, false) => unreachable!(),
            };
            let bw = gfx.fonts.measure_text(MEDIUM, 10.0, text).0 as i32 + 12;
            draw_rounded_rect(
                image,
                (tx as f32, badge_y as f32, (tx + bw) as f32, (badge_y + 17) as f32),
                5.0,
                Some(rgba(NEG_SOFT, 255)),
                None,
            );
            label(gfx, image, (tx + bw / 2, badge_y + 8), text, (MEDIUM, 10.0, NEG, Mm));
        }
    }

    // 卡片区与指标区之间的竖分割线
    draw_line(
        image,
        (DIVIDER_VX as f32, (ry0 + 22) as f32),
        (DIVIDER_VX as f32, (ry0 + rh - 22) as f32),
        rgba(DIVIDER, 255),
        1.0,
    );

    // 指标区（层级 1：大号主指标 + TOP1 / 差值胶囊；层级 2：无边框对齐次指标）
    let col_order: Vec<usize> = visible_column_indices(target, mode)
        .into_iter()
        .filter(|&idx| deck_column_visible(idx, deck, mode))
        .collect();
    let Some(&hero_col) = col_order.first() else {
        return;
    };
    let (mut hero_label, hero_value) = metric_value_for(hero_col, deck, mode);
    if hero_label == "PT"
        && let Some(boost) = additional.get("boost").filter(|b| !b.is_null())
    {
        hero_label = format!("PT · {boost}火");
    }

    let hero_y = ry0 + 48;
    let hero_color = if is_top { theme.accent } else { INK };
    label(gfx, image, (METRIC_X0, ry0 + 18), &hero_label, (RODIN, 11.5, MUTED, La));

    let hero_font_sz = if gfx.fonts.measure_text(RODIN, 38.0, &hero_value).0 <= 230.0 {
        38.0
    } else if gfx.fonts.measure_text(RODIN, 32.0, &hero_value).0 <= 230.0 {
        32.0
    } else {
        26.0
    };
    label(gfx, image, (METRIC_X0, hero_y), &hero_value, (RODIN, hero_font_sz, hero_color, Lm));
    let hero_w = gfx.fonts.measure_text(RODIN, hero_font_sz, &hero_value).0 as i32;

    if is_top {
        let bx = METRIC_X0 + hero_w + 14;
        draw_rounded_rect(
            image,
            (bx as f32, (hero_y - 10) as f32, (bx + 54) as f32, (hero_y + 10) as f32),
            6.0,
            Some(rgba(theme.accent_soft, 255)),
            None,
        );
        label(gfx, image, (bx + 27, hero_y), "TOP 1", (RODIN, 10.0, theme.accent_ink, Mm));
    } else if let Some(top) = first_deck
        && let Some((d_text, positive)) = metric_delta_for(hero_col, deck, top, mode)
    {
        let bx = METRIC_X0 + hero_w + 14;
        let dw = gfx.fonts.measure_text(RODIN, 11.5, &d_text).0 as i32 + 14;
        let (bg, fg) = if positive {
            (POS_SOFT, POS)
        } else {
            (NEG_SOFT, NEG)
        };
        if bx + dw <= METRIC_X1 {
            draw_rounded_rect(
                image,
                (bx as f32, (hero_y - 10) as f32, (bx + dw) as f32, (hero_y + 10) as f32),
                6.0,
                Some(rgba(bg, 255)),
                None,
            );
            label(gfx, image, (bx + dw / 2, hero_y), &d_text, (RODIN, 11.5, fg, Mm));
        }
    }

    let secondary: Vec<MetricCell> = col_order[1..]
        .iter()
        .map(|&col_idx| {
            let (lbl, val) = metric_value_for(col_idx, deck, mode);
            let delta = if !is_top {
                first_deck.and_then(|top| metric_delta_for(col_idx, deck, top, mode))
            } else {
                None
            };
            MetricCell {
                label: lbl,
                value: val,
                delta,
            }
        })
        .collect();

    if !secondary.is_empty() {
        draw_line(
            image,
            (METRIC_X0 as f32, (ry0 + 78) as f32),
            (METRIC_X1 as f32, (ry0 + 78) as f32),
            rgba(DIVIDER, 255),
            1.0,
        );
        let offsets: Vec<i32> = match secondary.len() {
            1 => vec![0],
            2 => vec![0, 140],
            3 => vec![0, 114, 224],
            4 => vec![0, 92, 168, 244],
            n => {
                let span = METRIC_X1 - METRIC_X0;
                (0..n).map(|k| (span * k as i32) / n as i32).collect()
            }
        };
        for (cell, off_x) in secondary.iter().zip(offsets) {
            let col_x = METRIC_X0 + off_x;
            label(gfx, image, (col_x, ry0 + 91), &cell.label, (MEDIUM, 11.0, MUTED, La));
            label(gfx, image, (col_x, ry0 + 110), &cell.value, (RODIN, 15.0, INK, La));
            if let Some((dv, positive)) = &cell.delta {
                let d_col = if *positive { POS } else { NEG };
                label(gfx, image, (col_x, ry0 + 132), dv, (RODIN, 11.0, d_col, La));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[tokio::test]
    async fn renders_recommendation_card_row_offline() {
        let fixture = RenderFixture::new();
        fixture.write("ondemand/jp/cards.json",r#"[{"id":1,"characterId":3,"attr":"cool","cardRarityType":"rarity_1","assetbundleName":"test"}]"#);
        fixture.png(
            "ondemand/jp/startapp/thumbnail/chara/test_normal.png",
            (32, 32),
        );
        fixture.png("static/chara/cardFrame_rarity_1.png", (32, 32));
        fixture.png("static/chara/rarity_star_normal.png", (32, 32));
        fixture.png("static/chara/icon_attribute_cool.png", (32, 32));
        assert_eq!(Mode("bonus").labels(), ["加成", "", "", "", ""]);
        assert_eq!(fmt_int(2_562_167), "2,562,167");
        assert_eq!(fmt_signed_int(-8), "-8");
        assert_eq!(fmt_signed_int(13_553), "+13,553");
        let card = json!({"card_id":1,"skill_level":4,"episode1_read":true});
        let output = Deck.render(&fixture.context(),json!({"recommend_type":"event","result_decks":[{"cards":[card,card,card,card,card],"score":10000,"total_power":20000,"event_bonus_rate":50,"multi_live_score_up":100,"live_score":12345}]})).await.unwrap();
        let image =
            image::load_from_memory_with_format(&output.images[0], image::ImageFormat::Jpeg)
                .unwrap()
                .into_rgb8();
        let expected_h = (HEADER_H + META_H + ROW_H + FOOTER_H + PAD_Y * 2) as u32;
        assert_eq!(image.dimensions(), (WIDTH as u32, expected_h));
        // 确认 5 张卡面缩略图已绘制
        for i in 0..5 {
            let x = (CARD_X0 + i * TILE_STEP + 30) as u32;
            let y = (PAD_Y + HEADER_H + META_H + 55) as u32;
            assert!(image.get_pixel(x, y)[1] < 120);
        }
        // 确认未读前/后篇时会动态增加行高
        let unread_card = json!({"card_id":1,"skill_level":4,"episode1_read":false});
        let unread_out = Deck.render(&fixture.context(),json!({"recommend_type":"event","result_decks":[{"cards":[unread_card,card,card,card,card],"score":10000,"total_power":20000,"event_bonus_rate":50,"multi_live_score_up":100,"live_score":12345}]})).await.unwrap();
        let unread_img =
            image::load_from_memory_with_format(&unread_out.images[0], image::ImageFormat::Jpeg)
                .unwrap()
                .into_rgb8();
        let expected_unread_h = (HEADER_H + META_H + ROW_H_UNREAD + FOOTER_H + PAD_Y * 2) as u32;
        assert_eq!(unread_img.dimensions(), (WIDTH as u32, expected_unread_h));
    }
}
