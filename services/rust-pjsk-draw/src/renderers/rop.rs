use std::collections::{BTreeMap, HashMap};

use crate::components::profile_header::{PjskHeaderData, draw_pjsk_profile_header};
use crate::core::{RenderOutput, RenderRequestContext, Renderer, Result};
use crate::gfx::{GfxContext, RenderContextGfxExt, TextAnchor};
use async_trait::async_trait;
use image::{Rgba, RgbaImage};
use serde::Deserialize;
use serde_json::Value;

use crate::renderers::common::{
    BOLD, MEDIUM, RODIN, SoftGlow, draw_stat_bar, make_style_gradient_bg, parse_payload,
    render_jpeg, rounded_panel_overlay,
};

pub(crate) struct Rop;

#[derive(Default, Deserialize)]
#[serde(default)]
struct Payload {
    diff: Option<String>,
    score: Value,
    header: Value,
    data_update_text: Option<String>,
    pjsk_type: i32,
}

type Score = BTreeMap<i32, [i64; 4]>;

const INK: Rgba<u8> = Rgba([66, 48, 80, 255]);
const MUTED: Rgba<u8> = Rgba([128, 108, 142, 255]);
const AP_COLOR: Rgba<u8> = Rgba([178, 120, 246, 255]);
const FC_COLOR: Rgba<u8> = Rgba([244, 114, 182, 255]);
const CLR_COLOR: Rgba<u8> = Rgba([245, 182, 66, 255]);
const TRACK_COLOR: Rgba<u8> = Rgba([230, 226, 242, 255]);

#[derive(Clone, Copy)]
enum DiffTheme {
    Master,
    Expert,
    Append,
}

impl DiffTheme {
    fn from_diff(diff: Option<&str>) -> Self {
        match diff.unwrap_or("master").trim().to_ascii_lowercase().as_str() {
            "expert" => Self::Expert,
            "append" => Self::Append,
            _ => Self::Master,
        }
    }

    fn header_title(self) -> &'static str {
        match self {
            Self::Master => "MASTER PROGRESS",
            Self::Expert => "EXPERT PROGRESS",
            Self::Append => "APPEND PROGRESS",
        }
    }

    fn short_label(self) -> &'static str {
        match self {
            Self::Master => "MASTER",
            Self::Expert => "EXPERT",
            Self::Append => "APPEND",
        }
    }

    fn high_threshold(self) -> i32 {
        match self {
            Self::Expert => 27,
            Self::Master | Self::Append => 30,
        }
    }

    fn bg_and_glows(self) -> ([u8; 3], [u8; 3], [SoftGlow; 2]) {
        match self {
            Self::Expert => (
                [255, 246, 250],
                [255, 234, 242],
                [
                    SoftGlow {
                        center: (180.0, 180.0),
                        radii: (380.0, 280.0),
                        color: Rgba([255, 208, 228, 95]),
                    },
                    SoftGlow {
                        center: (900.0, 860.0),
                        radii: (400.0, 300.0),
                        color: Rgba([240, 214, 255, 85]),
                    },
                ],
            ),
            Self::Append => (
                [249, 243, 255],
                [255, 236, 248],
                [
                    SoftGlow {
                        center: (180.0, 180.0),
                        radii: (380.0, 280.0),
                        color: Rgba([234, 198, 255, 95]),
                    },
                    SoftGlow {
                        center: (900.0, 860.0),
                        radii: (400.0, 300.0),
                        color: Rgba([255, 206, 236, 90]),
                    },
                ],
            ),
            Self::Master => (
                [248, 245, 255],
                [235, 243, 255],
                [
                    SoftGlow {
                        center: (180.0, 180.0),
                        radii: (380.0, 280.0),
                        color: Rgba([228, 206, 255, 90]),
                    },
                    SoftGlow {
                        center: (900.0, 860.0),
                        radii: (400.0, 300.0),
                        color: Rgba([204, 226, 255, 95]),
                    },
                ],
            ),
        }
    }
}

#[async_trait]
impl Renderer for Rop {
    fn name(&self) -> &'static str {
        "rop"
    }

    async fn render(&self, ctx: &RenderRequestContext, payload: Value) -> Result<RenderOutput> {
        let payload: Payload = parse_payload(payload)?;
        let theme = DiffTheme::from_diff(payload.diff.as_deref());
        let (top, bottom, glows) = theme.bg_and_glows();
        let mut image = make_style_gradient_bg((1050, 1000), top, bottom, &glows);
        let header = PjskHeaderData::from_payload(&payload.header);
        let mut assets = HashMap::new();
        if let Some(card_id) = header.user_decks.first() {
            let store = ctx.app.master_data.clone();
            let pjsk_type = payload.pjsk_type;
            let card_id = *card_id;
            if let Ok(Ok(cards)) = tokio::task::spawn_blocking(move || {
                store.master_data_by_id("cards.json", pjsk_type, "id")
            })
            .await
                && let Some(asset) = cards
                    .get(&card_id.to_string())
                    .and_then(|card| card["assetbundleName"].as_str())
            {
                assets.insert(card_id, asset.to_owned());
            }
        }

        let gfx = ctx.gfx()?;
        for (bounds, alpha) in [
            ((36, 212, 1014, 692), 165),
            ((36, 708, 594, 950), 178),
            ((610, 708, 1014, 950), 178),
        ] {
            rounded_panel_overlay(
                &gfx,
                &mut image,
                bounds,
                24,
                Rgba([255, 255, 255, alpha]),
                Some(Rgba([255, 255, 255, 232])),
            );
        }
        draw_pjsk_profile_header(
            ctx,
            &mut image,
            (36, 28, 1014, 192),
            &header,
            theme.header_title(),
            payload.pjsk_type,
            Some(&assets),
            None,
            false,
            true,
        )
        .await?;

        let score: Score = payload
            .score
            .as_object()
            .into_iter()
            .flatten()
            .filter_map(|(level, values)| {
                Some((
                    level.parse().ok()?,
                    serde_json::from_value(values.clone()).ok()?,
                ))
            })
            .collect();

        render_jpeg(gfx, 90, true, move |gfx| {
            draw_progress(
                gfx,
                &mut image,
                &score,
                theme,
                payload.data_update_text.as_deref(),
            );
            for pixel in image.pixels_mut() {
                pixel[3] = 255;
            }
            image
        })
        .await
    }
}

fn draw_progress(
    gfx: &GfxContext,
    image: &mut RgbaImage,
    score: &Score,
    theme: DiffTheme,
    update: Option<&str>,
) {
    let fonts = &gfx.fonts;
    fonts.draw_text(
        image,
        (60.0, 233.0),
        "LEVEL PROGRESS",
        RODIN,
        18.0,
        INK,
        TextAnchor::Lm,
        None,
    );

    draw_legend(gfx, image, 990, 233);

    let levels: Vec<(i32, [i64; 4])> = score
        .iter()
        .map(|(&lvl, &vals)| (lvl, vals))
        .filter(|(_, v)| v[3] > 0 || v[0] > 0 || v[1] > 0 || v[2] > 0)
        .collect();

    if !levels.is_empty() {
        let rows = levels.len().div_ceil(2);
        let grid_top = 258;
        let avail_h = 682 - grid_top;
        let step = (avail_h / rows as i32).clamp(46, 69);
        let card_h = (step - 8).min(61);
        let top_pad = (avail_h - (rows as i32 * step - 8)).max(0) / 2;

        for (idx, &(level, vals)) in levels.iter().enumerate() {
            let col = idx / rows;
            let row = idx % rows;
            let x = if col == 0 { 58 } else { 536 };
            let y = grid_top + top_pad + row as i32 * step;
            draw_level_card(gfx, image, level, vals, (x, y, 456, card_h));
        }
    }

    draw_distribution_chart(gfx, image, &levels);
    draw_summary_panel(gfx, image, &levels, theme);

    if let Some(update) = update {
        fonts.draw_text(
            image,
            (44.0, 974.0),
            update,
            MEDIUM,
            16.0,
            Rgba([106, 90, 122, 255]),
            TextAnchor::Lm,
            None,
        );
    }
}

fn draw_legend(gfx: &GfxContext, image: &mut RgbaImage, right_x: i32, mid_y: i32) {
    let items = [
        ("AP", AP_COLOR),
        ("FC", FC_COLOR),
        ("CLEAR", CLR_COLOR),
        ("TOTAL", TRACK_COLOR),
    ];
    let mut cursor = right_x;
    for &(label, color) in items.iter().rev() {
        let tw = gfx.fonts.measure_text(RODIN, 12.0, label).0.ceil() as i32;
        gfx.fonts.draw_text(
            image,
            (cursor as f32, mid_y as f32),
            label,
            RODIN,
            12.0,
            MUTED,
            TextAnchor::Rm,
            None,
        );
        cursor -= tw + 6;
        rounded_panel_overlay(
            gfx,
            image,
            (cursor - 11, mid_y - 5, cursor, mid_y + 6),
            3,
            color,
            None,
        );
        cursor -= 24;
    }
}

fn draw_level_card(
    gfx: &GfxContext,
    image: &mut RgbaImage,
    level: i32,
    [ap, fc, clear, total]: [i64; 4],
    (x, y, width, height): (i32, i32, i32, i32),
) {
    let denom = total.max(1);
    let all_ap = total > 0 && ap >= total;
    let all_fc = !all_ap && total > 0 && fc >= total;
    let outline = if all_ap {
        Some(Rgba([194, 152, 248, 235]))
    } else if all_fc {
        Some(Rgba([244, 156, 200, 220]))
    } else {
        Some(Rgba([234, 230, 246, 220]))
    };
    rounded_panel_overlay(
        gfx,
        image,
        (x, y, x + width, y + height),
        16,
        Rgba([255, 255, 255, 240]),
        outline,
    );

    let (badge_fill, badge_border, badge_ink) = if all_ap {
        (
            Rgba([240, 228, 255, 255]),
            Rgba([198, 154, 248, 255]),
            Rgba([116, 62, 186, 255]),
        )
    } else if all_fc {
        (
            Rgba([255, 234, 245, 255]),
            Rgba([244, 160, 204, 255]),
            Rgba([180, 56, 118, 255]),
        )
    } else {
        (
            Rgba([245, 241, 255, 255]),
            Rgba([226, 218, 244, 255]),
            INK,
        )
    };
    rounded_panel_overlay(
        gfx,
        image,
        (x + 10, y + 9, x + 82, y + height - 9),
        13,
        badge_fill,
        Some(badge_border),
    );
    gfx.fonts.draw_text(
        image,
        ((x + 46) as f32, (y + height / 2) as f32),
        &format!("Lv.{level}"),
        BOLD,
        17.0,
        badge_ink,
        TextAnchor::Mm,
        None,
    );

    let bar_h = if height >= 58 { 8 } else { 6 };
    let span = (height - 14 - bar_h).max(18);
    let step = span / 2;
    let start_y = y + (height - (2 * step + bar_h)) / 2;
    let num_x = (x + 190) as f32;
    let bar_l = x + 202;
    let bar_r = x + width - 14;

    for (i, (label, value, color)) in [
        ("AP", ap, AP_COLOR),
        ("FC", fc, FC_COLOR),
        ("CLR", clear, CLR_COLOR),
    ]
    .into_iter()
    .enumerate()
    {
        let yy = start_y + i as i32 * step;
        let mid = yy as f32 + bar_h as f32 / 2.0;
        gfx.fonts.draw_text(
            image,
            ((x + 94) as f32, mid),
            label,
            RODIN,
            10.5,
            MUTED,
            TextAnchor::Lm,
            None,
        );
        gfx.fonts.draw_text(
            image,
            (num_x, mid),
            &format!("{value}/{total}"),
            BOLD,
            13.5,
            INK,
            TextAnchor::Rm,
            None,
        );
        let ratio = (value as f64 / denom as f64).clamp(0.0, 1.0);
        draw_bar_min_dot(gfx, image, (bar_l, yy, bar_r, yy + bar_h), ratio, value > 0, color);
    }
}

fn draw_bar_min_dot(
    gfx: &GfxContext,
    image: &mut RgbaImage,
    (left, top, right, bottom): (i32, i32, i32, i32),
    ratio: f64,
    non_zero: bool,
    color: Rgba<u8>,
) {
    draw_stat_bar(gfx, image, (left, top, right, bottom), 0.0, color);
    if non_zero && ratio > 0.0 {
        let min_w = bottom - top;
        let fill_w = ((f64::from(right - left) * ratio.min(1.0)).round() as i32).max(min_w);
        let end = (left + fill_w).min(right);
        let radius = ((bottom - top) / 2) as u32;
        rounded_panel_overlay(gfx, image, (left, top, end, bottom), radius, color, None);
    }
}

fn draw_distribution_chart(
    gfx: &GfxContext,
    image: &mut RgbaImage,
    levels: &[(i32, [i64; 4])],
) {
    gfx.fonts.draw_text(
        image,
        (58.0, 730.0),
        "CLEAR DISTRIBUTION",
        RODIN,
        16.0,
        INK,
        TextAnchor::Lm,
        None,
    );
    gfx.fonts.draw_text(
        image,
        (572.0, 730.0),
        "柱顶为该等级总曲数",
        MEDIUM,
        12.0,
        MUTED,
        TextAnchor::Rm,
        None,
    );

    let active: Vec<(i32, [i64; 4])> = levels.iter().copied().filter(|(_, v)| v[3] > 0).collect();
    if active.is_empty() {
        return;
    }

    let left_x = 56.0f32;
    let plot_w = 516.0f32;
    let col_w = plot_w / active.len() as f32;
    let bar_w = (col_w * 0.56).round().clamp(14.0, 26.0) as i32;
    let y_top = 774;
    let y_bot = 908;
    let max_h = (y_bot - y_top) as f64;

    for (i, &(level, [ap, fc, clear, total])) in active.iter().enumerate() {
        let cx = (left_x + (i as f32 + 0.5) * col_w).round() as i32;
        let x0 = cx - bar_w / 2;
        let x1 = x0 + bar_w;
        let r_bar = (bar_w as u32 / 4).clamp(4, 7);

        rounded_panel_overlay(gfx, image, (x0, y_top, x1, y_bot), r_bar, TRACK_COLOR, None);

        for &(val, color) in &[
            (clear, CLR_COLOR),
            (fc, FC_COLOR),
            (ap, AP_COLOR),
        ] {
            if val <= 0 {
                continue;
            }
            let h = ((val as f64 / total as f64).clamp(0.0, 1.0) * max_h).round() as i32;
            let h = h.max(6).min(y_bot - y_top);
            rounded_panel_overlay(
                gfx,
                image,
                (x0, y_bot - h, x1, y_bot),
                r_bar.min((h / 2) as u32),
                color,
                None,
            );
        }

        gfx.fonts.draw_text(
            image,
            (cx as f32, 761.0),
            &total.to_string(),
            BOLD,
            12.0,
            MUTED,
            TextAnchor::Mm,
            None,
        );
        gfx.fonts.draw_text(
            image,
            (cx as f32, 927.0),
            &level.to_string(),
            BOLD,
            15.0,
            INK,
            TextAnchor::Mm,
            None,
        );
    }
}

fn draw_summary_panel(
    gfx: &GfxContext,
    image: &mut RgbaImage,
    levels: &[(i32, [i64; 4])],
    theme: DiffTheme,
) {
    let mut sum_ap = 0i64;
    let mut sum_fc = 0i64;
    let mut sum_clr = 0i64;
    let mut sum_tot = 0i64;

    let hi_lvl = theme.high_threshold();
    let mut hi_ap = 0i64;
    let mut hi_fc = 0i64;
    let mut hi_clr = 0i64;
    let mut hi_tot = 0i64;

    let mut near_goal: Option<(i32, &'static str, i64)> = None;
    let mut highest_fc: Option<(i32, i64)> = None;

    for &(lvl, [ap, fc, clr, tot]) in levels {
        sum_ap += ap;
        sum_fc += fc;
        sum_clr += clr;
        sum_tot += tot;
        if lvl >= hi_lvl {
            hi_ap += ap;
            hi_fc += fc;
            hi_clr += clr;
            hi_tot += tot;
        }
        if tot > 0 {
            if fc > 0 {
                highest_fc = Some((lvl, fc));
            }
            let gap_fc = tot - fc;
            let gap_ap = tot - ap;
            if gap_fc > 0 && gap_fc <= 5 {
                let better = near_goal.is_none_or(|(_, _, g)| gap_fc < g);
                if better {
                    near_goal = Some((lvl, "全FC", gap_fc));
                }
            } else if gap_ap > 0 && gap_ap <= 5 {
                let better = near_goal.is_none_or(|(_, _, g)| gap_ap < g);
                if better {
                    near_goal = Some((lvl, "全AP", gap_ap));
                }
            }
        }
    }

    gfx.fonts.draw_text(
        image,
        (632.0, 730.0),
        "SUMMARY",
        RODIN,
        16.0,
        INK,
        TextAnchor::Lm,
        None,
    );
    gfx.fonts.draw_text(
        image,
        (992.0, 730.0),
        &format!("{} · {} 首", theme.short_label(), sum_tot),
        MEDIUM,
        12.5,
        MUTED,
        TextAnchor::Rm,
        None,
    );

    let denom = sum_tot.max(1) as f64;
    for (i, (label, val, color)) in [
        ("ALL PERFECT", sum_ap, AP_COLOR),
        ("FULL COMBO", sum_fc, FC_COLOR),
        ("CLEAR", sum_clr, CLR_COLOR),
    ]
    .into_iter()
    .enumerate()
    {
        let y = 758 + i as i32 * 34;
        let pct = val as f64 / denom * 100.0;
        gfx.fonts.draw_text(
            image,
            (632.0, y as f32),
            label,
            RODIN,
            11.0,
            MUTED,
            TextAnchor::La,
            None,
        );
        gfx.fonts.draw_text(
            image,
            (992.0, (y + 1) as f32),
            &format!("{val}/{sum_tot}  ({pct:.1}%)"),
            BOLD,
            13.0,
            INK,
            TextAnchor::Ra,
            None,
        );
        draw_bar_min_dot(
            gfx,
            image,
            (632, y + 17, 992, y + 25),
            val as f64 / denom,
            val > 0,
            color,
        );
    }

    for (bx, title, line1, line2) in [
        (
            (632, 868, 807, 934),
            format!("Lv.{hi_lvl}+ 高难统计"),
            format!("FC {hi_fc}/{hi_tot} · AP {hi_ap}"),
            if hi_tot > 0 {
                format!(
                    "CLR {hi_clr}/{hi_tot} ({:.1}%)",
                    hi_clr as f64 / hi_tot as f64 * 100.0
                )
            } else {
                "CLR 0/0".into()
            },
        ),
        (
            (817, 868, 992, 934),
            if near_goal.is_some() {
                "近期目标提示".into()
            } else {
                "最高 FC 记录".into()
            },
            if let Some((lvl, kind, gap)) = near_goal {
                format!("Lv.{lvl} {kind} 差 {gap} 首")
            } else if let Some((lvl, cnt)) = highest_fc {
                format!("Lv.{lvl} ({cnt} 首)")
            } else {
                "暂无 FC 记录".into()
            },
            if let Some((lvl, cnt)) = highest_fc {
                if near_goal.is_some() {
                    format!("最高已 FC: Lv.{lvl} ({cnt}首)")
                } else {
                    format!("总 AP 率 {:.1}%", sum_ap as f64 / denom * 100.0)
                }
            } else {
                format!("总通关 {sum_clr}/{sum_tot}")
            },
        ),
    ] {
        rounded_panel_overlay(
            gfx,
            image,
            bx,
            12,
            Rgba([255, 255, 255, 215]),
            Some(Rgba([230, 224, 244, 220])),
        );
        gfx.fonts.draw_text(
            image,
            ((bx.0 + 11) as f32, (bx.1 + 14) as f32),
            &title,
            MEDIUM,
            11.0,
            MUTED,
            TextAnchor::Lm,
            None,
        );
        gfx.fonts.draw_text(
            image,
            ((bx.0 + 11) as f32, (bx.1 + 33) as f32),
            &line1,
            BOLD,
            12.0,
            INK,
            TextAnchor::Lm,
            None,
        );
        gfx.fonts.draw_text(
            image,
            ((bx.0 + 11) as f32, (bx.1 + 52) as f32),
            &line2,
            MEDIUM,
            11.0,
            MUTED,
            TextAnchor::Lm,
            None,
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::renderers::common::offline_context;

    #[tokio::test]
    async fn renders_jpeg_without_avatar() {
        let output = Rop
            .render(
                &offline_context(),
                serde_json::json!({
                    "diff": "expert", "score": {"21": [1, 2, 3, 4], "33+musicId": [123]},
                    "header": {"name": "Player"}, "data_update_text": "Cached data"
                }),
            )
            .await
            .unwrap();
        let image =
            image::load_from_memory_with_format(&output.images[0], image::ImageFormat::Jpeg)
                .unwrap();
        assert_eq!((image.width(), image.height()), (1050, 1000));
    }
}
