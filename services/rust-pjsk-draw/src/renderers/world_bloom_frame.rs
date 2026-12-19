use std::{
    collections::{HashSet, hash_map::RandomState},
    hash::BuildHasher,
};

use crate::components::{
    generatehonor,
    ui::{get_pjsk_asset_resized, paste_round_image},
};
use crate::core::{DrawError, RenderOutput, RenderRequestContext, Renderer, Result};
use crate::gfx::{
    GfxContext, RenderContextGfxExt, TextAnchor, image_to_png, paste_rgba, resize_lanczos,
};
use async_trait::async_trait;
use image::{Rgba, RgbaImage, imageops::crop_imm};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::renderers::common::*;

pub(crate) struct WorldBloomFrame;

const RING_W: i32 = 356;
const RING_H: i32 = 676;
const SCALE: u32 = 2;
const OUT_W: u32 = (RING_W as u32) * SCALE;
const OUT_H: u32 = (RING_H as u32) * SCALE;

const BASE_X: i32 = 16;
const BASE_Y: i32 = 28;
const BASE_W: u32 = 324;
const BASE_H: u32 = 639;

const INNER_X: u32 = 38;
const INNER_Y: u32 = 62;
const INNER_W: u32 = 636;
const INNER_H: u32 = 1266;
const INNER_R: u32 = 80;

#[derive(Clone, Copy)]
enum LayerAnchor {
    TopLeft,
    TopRight,
    BottomLeft,
    BottomRight,
    TopCenter,
}

const SINGLE_LAYERS: [(&str, LayerAnchor); 5] = [
    ("frame_lefttop.png", LayerAnchor::TopLeft),
    ("frame_righttop.png", LayerAnchor::TopRight),
    ("frame_leftbottom.png", LayerAnchor::BottomLeft),
    ("frame_rightbottom.png", LayerAnchor::BottomRight),
    ("frame_centertop.png", LayerAnchor::TopCenter),
];

const COMBO_LAYERS: [(usize, &str, LayerAnchor); 9] = [
    (2, "left", LayerAnchor::TopLeft),
    (3, "right", LayerAnchor::TopRight),
    (4, "left", LayerAnchor::BottomLeft),
    (5, "right", LayerAnchor::BottomRight),
    (1, "left", LayerAnchor::TopLeft),
    (1, "right", LayerAnchor::TopRight),
    (6, "left", LayerAnchor::BottomLeft),
    (6, "right", LayerAnchor::BottomRight),
    (1, "center", LayerAnchor::TopCenter),
];

#[derive(Default, Deserialize)]
#[serde(default)]
struct Payload {
    frame_id: Value,
    color: Value,
    #[serde(deserialize_with = "deserialize_ids")]
    character_ids: Vec<i64>,
    pjsk_type: i32,
    card_id: Value,
    leader_card_id: Value,
    leader_trained: Option<bool>,
    trained: Option<bool>,
    leader_level: Value,
    leader_master_rank: Value,
    player_name: Value,
    profile_name: Value,
    honors: Value,
}

fn frame_id_for_color(color: &str) -> Result<i64> {
    match color.trim().to_ascii_lowercase().as_str() {
        "100" | "tb" => Ok(20001),
        "1000" | "tk" => Ok(20002),
        _ => Err(DrawError::InvalidPayload(
            "边框颜色仅支持 100/tb 或 1000/tk".into(),
        )),
    }
}

fn expand_character_ids(ids: &[i64]) -> Result<[i64; 6]> {
    let expanded = match ids {
        [id] => [*id; 6],
        [a, b, c, d, e, f] => [*a, *b, *c, *d, *e, *f],
        _ => {
            return Err(DrawError::InvalidPayload(
                "角色缩写需要正好提供 1 个或 6 个".into(),
            ));
        }
    };
    if expanded.iter().all(|id| (1..=26).contains(id)) {
        Ok(expanded)
    } else {
        Err(DrawError::InvalidPayload(
            "角色缩写无法映射到有效角色".into(),
        ))
    }
}

fn resolve_frame<'a>(
    id: i64,
    frames: &'a [Value],
    groups: &'a [Value],
) -> Result<(&'a Value, &'a Value)> {
    let frame = frames
        .iter()
        .find(|row| number(&row["id"]) == id)
        .ok_or_else(|| render_error(format!("找不到边框 ID {id}")))?;
    let parts_count = number(&frame["partsCount"]);
    if parts_count != 0 && parts_count != 6 {
        return Err(render_error(format!(
            "边框 ID {id} 的部件数 {parts_count} 暂不支持"
        )));
    }
    let group_id = number(&frame["playerFrameGroupId"]);
    let group = groups
        .iter()
        .find(|row| number(&row["id"]) == group_id && !string(&row["assetbundleName"]).is_empty())
        .ok_or_else(|| render_error(format!("找不到边框组 {group_id} 的资源映射")))?;
    Ok((frame, group))
}

fn resolve_frame_parts(group: i64, ids: [i64; 6], parts: &[Value]) -> Result<Vec<i64>> {
    ids.into_iter()
        .enumerate()
        .map(|(i, id)| {
            parts
                .iter()
                .find(|row| {
                    number(&row["playerFrameGroupId"]) == group
                        && number(&row["gameCharacterId"]) == id
                })
                .map(|row| number(&row["id"]))
                .filter(|&id| id > 0)
                .ok_or_else(|| render_error(format!("part{} 找不到角色 ID {id} 的边框部件", i + 1)))
        })
        .collect()
}

fn choose_card<'a>(
    cards: &'a [Value],
    payload: &Payload,
    character: i64,
    random: &RandomState,
) -> Result<(&'a Value, bool)> {
    let explicit = number(&payload.card_id);
    let leader = number(&payload.leader_card_id);
    let usable = |row: &&Value| !string(&row["assetbundleName"]).is_empty() && !row["id"].is_null();
    let lookup = |id| {
        cards
            .iter()
            .rev()
            .filter(usable)
            .find(|row| number(&row["id"]) == id)
    };
    let (card, default_trained) = if explicit != 0 {
        (
            lookup(explicit)
                .ok_or_else(|| render_error(format!("卡牌 ID {explicit} 不存在或没有立绘资源")))?,
            false,
        )
    } else if let Some(card) = (leader != 0).then(|| lookup(leader)).flatten() {
        (card, payload.leader_trained.unwrap_or_default())
    } else {
        let all: Vec<_> = cards.iter().filter(usable).collect();
        let matching: Vec<_> = all
            .iter()
            .copied()
            .filter(|row| number(&row["characterId"]) == character)
            .collect();
        let pool = if matching.is_empty() { &all } else { &matching };
        if pool.is_empty() {
            return Err(render_error("cards.json 中没有可用卡牌"));
        }
        (
            pool[random.hash_one("card") as usize % pool.len()],
            random.hash_one("trained") % 2 == 0,
        )
    };
    let trained = matches!(string(&card["cardRarityType"]), "rarity_3" | "rarity_4")
        && payload.trained.unwrap_or(default_trained);
    Ok((card, trained))
}

fn nine_slice_rgba(src: &RgbaImage, target_w: u32, target_h: u32) -> RgbaImage {
    let (bx, by, bw, bh) = alpha_bounds(src, 10);
    if bw == 0 || bh == 0 {
        return RgbaImage::new(target_w, target_h);
    }
    let cropped = crop_imm(src, bx, by, bw, bh).to_image();
    let (sw, sh) = cropped.dimensions();
    let edge = 46u32
        .min(sw / 3)
        .min(sh / 3)
        .min(target_w / 2)
        .min(target_h / 2);
    if edge == 0 || sw <= edge * 2 || sh <= edge * 2 {
        return resize_lanczos(&cropped, target_w, target_h);
    }

    let sx_bands = [(0, edge), (edge, sw - edge * 2), (sw - edge, edge)];
    let sy_bands = [(0, edge), (edge, sh - edge * 2), (sh - edge, edge)];
    let dx_bands = [(0, edge), (edge, target_w - edge * 2), (target_w - edge, edge)];
    let dy_bands = [(0, edge), (edge, target_h - edge * 2), (target_h - edge, edge)];

    let mut out = RgbaImage::new(target_w, target_h);
    for (row, (&(sy, sh_band), &(dy, dh_band))) in
        sy_bands.iter().zip(dy_bands.iter()).enumerate()
    {
        for (col, (&(sx, sw_band), &(dx, dw_band))) in
            sx_bands.iter().zip(dx_bands.iter()).enumerate()
        {
            if dw_band == 0 || dh_band == 0 || sw_band == 0 || sh_band == 0 {
                continue;
            }
            if row == 1 && col == 1 {
                continue;
            }
            let patch = crop_imm(&cropped, sx, sy, sw_band, sh_band).to_image();
            if row != 1 && col != 1 {
                paste_rgba(&mut out, &patch, dx as i32, dy as i32);
            } else {
                let stretched = resize_lanczos(&patch, dw_band, dh_band);
                paste_rgba(&mut out, &stretched, dx as i32, dy as i32);
            }
        }
    }
    out
}

fn compose_ring(base: &RgbaImage, layers: &[(LayerAnchor, RgbaImage)]) -> RgbaImage {
    let mut ring = RgbaImage::new(RING_W as u32, RING_H as u32);
    let stretched_base = nine_slice_rgba(base, BASE_W, BASE_H);
    paste_rgba(&mut ring, &stretched_base, BASE_X, BASE_Y);
    for (anchor, layer) in layers {
        let lw = layer.width() as i32;
        let lh = layer.height() as i32;
        let (x, y) = match anchor {
            LayerAnchor::TopLeft => (0, 0),
            LayerAnchor::TopRight => (RING_W - lw, 0),
            LayerAnchor::BottomLeft => (0, RING_H - lh),
            LayerAnchor::BottomRight => (RING_W - lw, RING_H - lh),
            LayerAnchor::TopCenter => ((RING_W - lw) / 2, 0),
        };
        paste_rgba(&mut ring, layer, x, y);
    }
    ring
}

fn cover(image: &RgbaImage, width: u32, height: u32) -> RgbaImage {
    if image.is_empty() {
        return RgbaImage::new(width, height);
    }
    let (x, y, w, h) = alpha_bounds(image, 0);
    if w == 0 || h == 0 {
        return RgbaImage::new(width, height);
    }
    let scale = (width as f64 / w as f64).max(height as f64 / h as f64);
    let image = resize_lanczos(
        &crop_imm(image, x, y, w, h).to_image(),
        ((w as f64 * scale).round() as u32).max(width),
        ((h as f64 * scale).round() as u32).max(height),
    );
    crop_imm(
        &image,
        (image.width() - width) / 2,
        ((image.height() - height) as f64 * 0.04).round() as u32,
        width,
        height,
    )
    .to_image()
}

fn honor_choices<'a>(
    character: i64,
    chapters: &[Value],
    events: &[Value],
    groups: &[Value],
    honors: &'a [Value],
) -> Vec<&'a Value> {
    let mut names = HashSet::new();
    for chapter in chapters.iter().filter(|row| {
        number(&row["gameCharacterId"]) == character
            && row["worldBloomChapterType"] == "game_character"
    }) {
        if let Some(event) = events
            .iter()
            .find(|row| number(&row["id"]) == number(&chapter["eventId"]))
        {
            let name = string(&event["name"]);
            if !name.is_empty() {
                names.insert(format!("{name} 総合"));
                names.insert(format!(
                    "{name} チャプター{}",
                    number(&chapter["chapterNo"])
                ));
            }
        }
    }
    let groups: HashSet<_> = groups
        .iter()
        .filter(|row| row["honorType"] == "event" && names.contains(string(&row["name"])))
        .map(|row| number(&row["id"]))
        .collect();
    let mut seen = HashSet::new();
    honors
        .iter()
        .filter(|row| {
            groups.contains(&number(&row["groupId"]))
                && string(&row["assetbundleName"]).starts_with("honor_top_000100")
                && seen.insert(number(&row["id"]))
        })
        .collect()
}

async fn draw_honors(
    ctx: &RenderRequestContext,
    choices: Vec<Value>,
    server: i32,
) -> Vec<RgbaImage> {
    let mut images = Vec::new();
    for honor in choices {
        if let Ok(Some(image)) = generatehonor(ctx, &honor, images.is_empty(), &[], server).await {
            images.push(image);
        }
        if images.len() == 3 {
            break;
        }
    }
    images
}

async fn fallback_honors(
    ctx: &RenderRequestContext,
    character: i64,
    server: i32,
    random: &RandomState,
) -> Vec<RgbaImage> {
    let load = |file| ctx.app.master_data.load_master_data(file, server);
    let (Ok(chapters), Ok(events), Ok(groups), Ok(honors)) = (
        load("worldBlooms.json"),
        load("events.json"),
        load("honorGroups.json"),
        load("honors.json"),
    ) else {
        return Vec::new();
    };
    let mut choices = honor_choices(
        character,
        rows(&chapters),
        rows(&events),
        rows(&groups),
        rows(&honors),
    );
    choices.sort_by_key(|row| random.hash_one(number(&row["id"])));
    draw_honors(
        ctx,
        choices
            .into_iter()
            .map(|row| json!({"honorId":number(&row["id"]),"profileHonorType":"normal","honorLevel":1}))
            .collect(),
        server,
    )
    .await
}

async fn fetch_frame_asset(
    ctx: &RenderRequestContext,
    category: &str,
    filename: &str,
    server: i32,
) -> Result<RgbaImage> {
    get_pjsk_asset_resized(ctx, category, filename, server, None)
        .await?
        .ok_or_else(|| render_error(format!("边框资源缺失：{category}/{filename}")))
}

#[async_trait]
impl Renderer for WorldBloomFrame {
    fn name(&self) -> &'static str {
        "world_bloom_frame"
    }

    async fn render(&self, ctx: &RenderRequestContext, payload: Value) -> Result<RenderOutput> {
        let payload: Payload = parse_payload(payload)?;
        let frame_id = if payload.frame_id.is_null() && !payload.color.is_null() {
            let color = payload
                .color
                .as_str()
                .map(str::to_owned)
                .unwrap_or_else(|| payload.color.to_string());
            frame_id_for_color(&color)?
        } else {
            number(&payload.frame_id)
        };
        let server = payload.pjsk_type;
        let load = |file| ctx.app.master_data.load_master_data(file, server);
        let frames = load("playerFrames.json")?;
        let groups = load("playerFrameGroups.json")?;
        let cards = load("cards.json")?;
        let (frame, group) = resolve_frame(frame_id, rows(&frames), rows(&groups))?;
        let parts_count = number(&frame["partsCount"]);
        let group_name = string(&group["assetbundleName"]).to_owned();

        let (primary_char, base_category, layer_specs): (i64, String, Vec<(String, String, LayerAnchor)>) =
            if parts_count == 6 {
                let ids = expand_character_ids(&payload.character_ids)?;
                let parts_master = load("playerFrameParts.json")?;
                let part_ids =
                    resolve_frame_parts(number(&group["id"]), ids, rows(&parts_master))?;
                let base_cat = format!(
                    "startapp/player_frame/{group_name}/{frame_id}/{}/vertical",
                    part_ids[0]
                );
                let specs = COMBO_LAYERS
                    .into_iter()
                    .map(|(part, side, anchor)| {
                        let cat = format!(
                            "startapp/player_frame/{group_name}/{frame_id}/{}/vertical",
                            part_ids[part - 1]
                        );
                        (cat, format!("frame_parts{part}_{side}.png"), anchor)
                    })
                    .collect();
                (ids[0], base_cat, specs)
            } else {
                let primary = match number(&frame["gameCharacterId"]) {
                    id if (1..=26).contains(&id) => id,
                    _ => payload
                        .character_ids
                        .first()
                        .copied()
                        .filter(|id| (1..=26).contains(id))
                        .unwrap_or(1),
                };
                if !(1..=26).contains(&primary) {
                    return Err(DrawError::InvalidPayload(
                        "角色 ID 无效，需要在 1..=26 之间".into(),
                    ));
                }
                let cat = format!("startapp/player_frame/{group_name}/{frame_id}/vertical");
                let specs = SINGLE_LAYERS
                    .into_iter()
                    .map(|(filename, anchor)| (cat.clone(), filename.to_string(), anchor))
                    .collect();
                (primary, cat, specs)
            };

        let random = RandomState::new();
        let (card, trained) = choose_card(rows(&cards), &payload, primary_char, &random)?;
        let cut_category = format!(
            "startapp/character/member_cutout/{}",
            string(&card["assetbundleName"])
        );
        let cut_filename = if trained {
            "after_training.png"
        } else {
            "normal.png"
        };

        let mut assets = tokio::task::JoinSet::new();
        let layer_count = layer_specs.len();
        for (index, (category, filename, _anchor)) in layer_specs.iter().cloned().enumerate() {
            let ctx = ctx.clone();
            assets.spawn(async move {
                let image = fetch_frame_asset(&ctx, &category, &filename, server).await?;
                Ok::<_, DrawError>((index, image))
            });
        }
        let base_fut = fetch_frame_asset(ctx, &base_category, "frame_base.png", server);
        let illust_fut = get_pjsk_asset_resized(ctx, &cut_category, cut_filename, server, None);
        let (base_res, illust_res) = tokio::join!(base_fut, illust_fut);
        let base_image = base_res?;
        let illustration = illust_res?
            .ok_or_else(|| render_error(format!("立绘资源缺失：{cut_category}/{cut_filename}")))?;

        let mut layers: Vec<(LayerAnchor, RgbaImage)> = layer_specs
            .into_iter()
            .map(|(_, _, anchor)| (anchor, RgbaImage::new(0, 0)))
            .collect();
        while let Some(result) = assets.join_next().await {
            let (index, image) = result.map_err(render_error)??;
            if index < layer_count {
                layers[index].1 = image;
            }
        }

        let rarity = string(&card["cardRarityType"]).to_owned();
        let character = match number(&card["characterId"]) {
            0 => primary_char,
            id => id,
        };
        let leader = number(&payload.leader_card_id);
        let is_leader = leader != 0 && number(&card["id"]) == leader;
        let level = if is_leader && number(&payload.leader_level) > 0 {
            number(&payload.leader_level)
        } else {
            match rarity.as_str() {
                "rarity_1" => 20,
                "rarity_2" => 30,
                "rarity_3" => 50,
                _ => 60,
            }
        };
        let rank = if is_leader && !payload.leader_master_rank.is_null() {
            number(&payload.leader_master_rank)
        } else {
            1 + (random.hash_one("rank") % 5) as i64
        };
        let default_name = ctx
            .app
            .getcharaname(character, None, server)
            .ok()
            .flatten()
            .unwrap_or_default();
        let profile_name = if is_leader {
            string(&payload.profile_name).trim()
        } else {
            ""
        };
        let name = [
            string(&payload.player_name).trim(),
            profile_name,
            &default_name,
            "Player",
        ]
        .into_iter()
        .find(|name| !name.is_empty())
        .unwrap_or("Player")
        .to_owned();
        let mut honors = Vec::new();
        if is_leader {
            let mut given = rows(&payload.honors).to_vec();
            given.sort_by_key(|row| row["seq"].as_i64().unwrap_or(9));
            honors = draw_honors(ctx, given, server).await;
        }
        if honors.is_empty() {
            honors = fallback_honors(ctx, character, server, &random).await;
        }
        let gfx = ctx.gfx()?;
        let static_dir = ctx.app.paths.static_dir.clone();
        tokio::task::spawn_blocking(move || {
            let icon = |name: &str, size| {
                gfx.cache
                    .open_pjsk_image(static_dir.join(format!("chara/{name}.png")), Some(size))
                    .ok()
            };
            let stars = if rarity == "rarity_birthday" {
                icon("rarity_birthday", (52, 50)).map(|img| (*img).clone())
            } else if let Some(count) = rarity
                .strip_prefix("rarity_")
                .and_then(|s| s.parse::<u32>().ok())
                .filter(|n| (1..=4).contains(n))
            {
                icon(
                    if trained {
                        "rarity_star_afterTraining"
                    } else {
                        "rarity_star_normal"
                    },
                    (44, 44),
                )
                .map(|star| {
                    let mut row = RgbaImage::new(46 * (count - 1) + 44, 44);
                    for i in 0..count {
                        paste_rgba(&mut row, &star, (i * 46) as i32, 0);
                    }
                    row
                })
            } else {
                None
            };
            let master = (rank > 0)
                .then(|| icon(&format!("train_rank_{rank}"), (96, 96)))
                .flatten();
            let ring = compose_ring(&base_image, &layers);
            let image = compose(
                &gfx,
                &ring,
                &illustration,
                stars.as_ref(),
                master.as_deref(),
                level,
                &name,
                &honors,
            );
            image_to_png(&image, false, &gfx.fonts)
                .map(RenderOutput::single)
                .map_err(render_error)
        })
        .await
        .map_err(render_error)?
    }
}

#[allow(clippy::too_many_arguments)]
fn compose(
    gfx: &GfxContext,
    ring: &RgbaImage,
    illustration: &RgbaImage,
    stars: Option<&RgbaImage>,
    master: Option<&RgbaImage>,
    level: i64,
    name: &str,
    honors: &[RgbaImage],
) -> RgbaImage {
    let mut canvas = RgbaImage::new(OUT_W, OUT_H);
    let panel_bg = rgba([247, 248, 252], 255);
    for y in INNER_Y..(INNER_Y + INNER_H) {
        for x in INNER_X..(INNER_X + INNER_W) {
            canvas.put_pixel(x, y, panel_bg);
        }
    }

    const CUT_H: u32 = 824;
    paste_round_image(
        &gfx.cache,
        &mut canvas,
        &cover(illustration, INNER_W, CUT_H),
        (INNER_X as i32, INNER_Y as i32),
        (INNER_W, CUT_H),
        0,
    );

    const FADE_H: u32 = 64;
    let fade_top = INNER_Y + CUT_H - FADE_H;
    let fade = RgbaImage::from_fn(INNER_W, FADE_H, |_, dy| {
        let t = dy as f32 / (FADE_H - 1) as f32;
        rgba([247, 248, 252], (t * t * 255.0).round() as u8)
    });
    paste_rgba(&mut canvas, &fade, INNER_X as i32, fade_top as i32);

    if let Some(stars) = stars {
        paste_rgba(&mut canvas, stars, 76, 796 - stars.height() as i32 / 2);
    }
    if let Some(master) = master {
        paste_rgba(&mut canvas, master, 540, 770);
    }
    let stroke = Some((4, rgba([42, 50, 74], 235)));
    gfx.fonts.draw_text(
        &mut canvas,
        (76., 848.),
        "Lv.",
        RODIN,
        34.,
        Rgba([255; 4]),
        TextAnchor::Lm,
        stroke,
    );
    gfx.fonts.draw_text(
        &mut canvas,
        (132., 845.),
        &level.to_string(),
        RODIN,
        48.,
        Rgba([255; 4]),
        TextAnchor::Lm,
        stroke,
    );
    let name = fit_text(&gfx.fonts, name, BOLD, 48., 560.);
    gfx.fonts.draw_text(
        &mut canvas,
        (356., 946.),
        &name,
        BOLD,
        48.,
        rgba([58, 65, 92], 255),
        TextAnchor::Mm,
        None,
    );
    if let Some(main) = honors.first() {
        paste_rgba(
            &mut canvas,
            &resize_lanczos(main, 540, 112),
            (OUT_W as i32 - 540) / 2,
            1004,
        );
    }
    let subs = honors.len().saturating_sub(1).min(2) as i32;
    if subs > 0 {
        let total_w = subs * 258 + (subs - 1) * 24;
        let start_x = (OUT_W as i32 - total_w) / 2;
        for (i, honor) in honors.iter().skip(1).take(2).enumerate() {
            paste_rgba(
                &mut canvas,
                &resize_lanczos(honor, 258, 112),
                start_x + 282 * i as i32,
                1138,
            );
        }
    }

    let mask = gfx
        .cache
        .get_rounded_rect_mask((INNER_W, INNER_H), INNER_R);
    for (x, y, pixel) in canvas.enumerate_pixels_mut() {
        let alpha = if x >= INNER_X
            && y >= INNER_Y
            && x < INNER_X + INNER_W
            && y < INNER_Y + INNER_H
        {
            mask[(x - INNER_X, y - INNER_Y)][0]
        } else {
            0
        };
        pixel[3] = (u16::from(pixel[3]) * u16::from(alpha) / 255) as u8;
    }

    let ring_2x = resize_lanczos(ring, OUT_W, OUT_H);
    paste_rgba(&mut canvas, &ring_2x, 0, 0);
    canvas
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write_custom_png(fixture: &RenderFixture, rel: &str, img: &RgbaImage) {
        let mut bytes = std::io::Cursor::new(Vec::new());
        img.write_to(&mut bytes, image::ImageFormat::Png).unwrap();
        fixture.write(rel, bytes.into_inner());
    }

    fn write_frame_base(fixture: &RenderFixture, rel: &str) {
        let mut base = RgbaImage::new(132, 132);
        let r = 36i32;
        for y in 0..132i32 {
            for x in 0..132i32 {
                let cx = if x < r {
                    r - x
                } else if x >= 132 - r {
                    x - (131 - r)
                } else {
                    0
                };
                let cy = if y < r {
                    r - y
                } else if y >= 132 - r {
                    y - (131 - r)
                } else {
                    0
                };
                let outside_corner = cx > 0 && cy > 0 && (cx * cx + cy * cy) > (r * r);
                let on_edge = x < 6 || x >= 126 || y < 6 || y >= 126;
                let on_arc = cx > 0 && cy > 0 && (cx * cx + cy * cy) >= ((r - 6) * (r - 6));
                if !outside_corner && (on_edge || on_arc) {
                    base.put_pixel(x as u32, y as u32, Rgba([255, 180, 210, 255]));
                }
            }
        }
        write_custom_png(fixture, rel, &base);
    }

    fn write_transparent_part(fixture: &RenderFixture, rel: &str, size: (u32, u32)) {
        let mut img = RgbaImage::new(size.0, size.1);
        let mx = size.0 / 2;
        let my = size.1 / 2;
        img.put_pixel(mx, my, Rgba([255, 140, 190, 255]));
        write_custom_png(fixture, rel, &img);
    }

    #[test]
    fn parses_parts_and_resolves_frame() {
        let input: Payload = parse_payload(json!({"character_ids":["3"],"color":" TK "})).unwrap();
        let ids = expand_character_ids(&input.character_ids).unwrap();
        assert_eq!(ids, [3; 6]);
        assert!(expand_character_ids(&[27]).is_err());
        let id = frame_id_for_color(string(&input.color)).unwrap();
        let frames = json!([
            {"id":id,"partsCount":6,"playerFrameGroupId":12},
            {"id":10003,"partsCount":0,"playerFrameGroupId":11,"gameCharacterId":3}
        ]);
        let groups = json!([
            {"id":11,"assetbundleName":"frame_0001"},
            {"id":12,"assetbundleName":"wb"}
        ]);
        let parts = json!([{"id":42,"playerFrameGroupId":12,"gameCharacterId":3}]);
        let (_frame, group) = resolve_frame(id, rows(&frames), rows(&groups)).unwrap();
        assert_eq!(
            resolve_frame_parts(number(&group["id"]), ids, rows(&parts)).unwrap(),
            vec![42; 6]
        );
        let (single, single_group) = resolve_frame(10003, rows(&frames), rows(&groups)).unwrap();
        assert_eq!(number(&single["partsCount"]), 0);
        assert_eq!(string(&single_group["assetbundleName"]), "frame_0001");
    }

    #[tokio::test]
    async fn composes_six_offline_parts_into_transparent_png() {
        let fixture = RenderFixture::new();
        fixture.write(
            "ondemand/jp/playerFrames.json",
            r#"[{"id":20001,"partsCount":6,"playerFrameGroupId":12}]"#,
        );
        fixture.write(
            "ondemand/jp/playerFrameGroups.json",
            r#"[{"id":12,"assetbundleName":"wb"}]"#,
        );
        fixture.write(
            "ondemand/jp/playerFrameParts.json",
            r#"[{"id":42,"playerFrameGroupId":12,"gameCharacterId":3}]"#,
        );
        fixture.write(
            "ondemand/jp/cards.json",
            r#"[{"id":1,"characterId":3,"cardRarityType":"rarity_4","assetbundleName":"test"}]"#,
        );
        fixture.png(
            "ondemand/jp/startapp/character/member_cutout/test/after_training.png",
            (80, 120),
        );
        write_frame_base(
            &fixture,
            "ondemand/jp/startapp/player_frame/wb/20001/42/vertical/frame_base.png",
        );
        for (part, side, _) in COMBO_LAYERS {
            write_transparent_part(
                &fixture,
                &format!("ondemand/jp/startapp/player_frame/wb/20001/42/vertical/frame_parts{part}_{side}.png"),
                (12, 16),
            );
        }
        let ctx = fixture.context();
        let output = WorldBloomFrame
            .render(
                &ctx,
                json!({
                    "frame_id":20001,"character_ids":[3],"card_id":1,"trained":true,"player_name":"Player"
                }),
            )
            .await
            .unwrap();
        let image = image::load_from_memory_with_format(&output.images[0], image::ImageFormat::Png)
            .unwrap()
            .into_rgba8();
        assert_eq!(image.dimensions(), (OUT_W, OUT_H));
        assert_eq!(image[(0, 0)][3], 0);
        assert_eq!(image[(40, 64)][3], 0);
        assert!(image[(36, 400)][3] >= 240);
        assert_eq!(image[(38, 400)][3], 255);
        assert_eq!(image[(356, 356)][3], 255);
    }

    #[tokio::test]
    async fn composes_wl2_single_frame_with_nine_slice_base() {
        let fixture = RenderFixture::new();
        fixture.write(
            "ondemand/jp/playerFrames.json",
            r#"[{"id":10001,"partsCount":0,"playerFrameGroupId":1,"gameCharacterId":1}]"#,
        );
        fixture.write(
            "ondemand/jp/playerFrameGroups.json",
            r#"[{"id":1,"assetbundleName":"frame_0001"}]"#,
        );
        fixture.write("ondemand/jp/playerFrameParts.json", r#"[]"#);
        fixture.write(
            "ondemand/jp/cards.json",
            r#"[{"id":1,"characterId":1,"cardRarityType":"rarity_4","assetbundleName":"test"}]"#,
        );
        fixture.png(
            "ondemand/jp/startapp/character/member_cutout/test/after_training.png",
            (80, 120),
        );
        write_frame_base(
            &fixture,
            "ondemand/jp/startapp/player_frame/frame_0001/10001/vertical/frame_base.png",
        );
        for (filename, anchor) in SINGLE_LAYERS {
            let size = match anchor {
                LayerAnchor::TopLeft | LayerAnchor::TopRight => (130, 352),
                LayerAnchor::BottomLeft => (226, 352),
                LayerAnchor::BottomRight => (72, 352),
                LayerAnchor::TopCenter => (108, 90),
            };
            write_transparent_part(
                &fixture,
                &format!("ondemand/jp/startapp/player_frame/frame_0001/10001/vertical/{filename}"),
                size,
            );
        }
        let ctx = fixture.context();
        let output = WorldBloomFrame
            .render(
                &ctx,
                json!({
                    "frame_id":10001,"character_ids":[1],"card_id":1,"trained":true,"player_name":"Ichika"
                }),
            )
            .await
            .unwrap();
        let image = image::load_from_memory_with_format(&output.images[0], image::ImageFormat::Png)
            .unwrap()
            .into_rgba8();
        assert_eq!(image.dimensions(), (OUT_W, OUT_H));
        assert_eq!(image[(0, 0)][3], 0);
        assert_eq!(image[(40, 64)][3], 0);
        assert!(image[(36, 400)][3] >= 240);
        assert_eq!(image[(38, 400)][3], 255);
        assert_eq!(image[(356, 356)][3], 255);
        assert_eq!(image[(356, 1200)][3], 255);
    }
}
