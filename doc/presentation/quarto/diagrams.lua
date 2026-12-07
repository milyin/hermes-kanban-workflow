-- Render the common slide source as Quarto blocks with inline SVG artwork.
local function read_file(path, mode)
  local file = assert(io.open(path, mode or "r"))
  local content = file:read("*a")
  file:close()
  return content
end

local base64_digits = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

local function base64(data)
  local chunks = {}
  for index = 1, #data, 3 do
    local first, second, third = data:byte(index, index + 2)
    local word = (first << 16) | ((second or 0) << 8) | (third or 0)
    local function digit(shift)
      local position = ((word >> shift) & 63) + 1
      return base64_digits:sub(position, position)
    end
    chunks[#chunks + 1] = digit(18) .. digit(12) ..
      (second and digit(6) or "=") .. (third and digit(0) or "=")
  end
  return table.concat(chunks)
end

local image_types = {png = "image/png", svg = "image/svg+xml", webp = "image/webp"}
local inline_images = {}

local function embed_image(directory, path)
  local filename = directory .. path
  if inline_images[filename] == nil then
    local extension = assert(path:match("%.(%w+)$"), "Image has no extension: " .. path)
    local media_type = assert(image_types[extension], "Unsupported drawing image: " .. path)
    inline_images[filename] = "data:" .. media_type .. ";base64," .. base64(read_file(filename, "rb"))
  end
  return inline_images[filename]
end

local function diagram(slide)
  local path = "../" .. slide.diagram
  local namespace = assert(slide.namespace, "An editable diagram needs an ID namespace")
  assert(namespace:match("^[%w-]+$"), "Invalid diagram ID namespace: " .. namespace)
  local directory = path:match("^(.*[/])") or ""
  local source = assert(read_file(path):match("(<svg[%s>].*</svg>)"), "Invalid SVG: " .. path)
  local view_width = slide.view_width and string.format("%d", slide.view_width)
  if view_width then
    assert(view_width:match("^[1-9]%d*$"), "Invalid diagram view-width: " .. view_width)
    source = source:gsub("^<svg%s[^>]*>", function(root)
      root = root:gsub('(%swidth=")[^"]+"', function(prefix) return prefix .. view_width .. '"' end, 1)
      local adjusted, changes = root:gsub('(%sviewBox="0 0 )[%d.]+(%s[%d.]+")', function(prefix, suffix)
        return prefix .. view_width .. suffix
      end, 1)
      assert(changes == 1, "Expected a zero-origin SVG viewBox in " .. path)
      return adjusted
    end, 1)
  end
  local ids, controlled = {}, {}
  for _, id in ipairs(slide.animation and slide.animation.initial_hidden or {}) do
    controlled[id] = true
  end

  source = source:gsub('(%s+id%s*=%s*")([^"]+)"', function(attribute, id)
    assert(ids[id] == nil, "Duplicate SVG ID in " .. path .. ": " .. id)
    ids[id] = namespace .. "-" .. id
    local target = controlled[id] and ' data-animation-target="' .. id .. '"' or ''
    return attribute .. ids[id] .. '"' .. target
  end)
  source = source:gsub('(%s+[%w:]*href%s*=%s*")([^"]+)"', function(attribute, target)
    if target:sub(1, 1) == "#" then
      return attribute .. "#" .. assert(ids[target:sub(2)], "Unknown SVG reference: " .. target) .. '"'
    end
  end)
  source = source:gsub("<image%s[^>]*>", function(image)
    return (image:gsub('(%s+[%w:]*href%s*=%s*")([^"]+)"', function(attribute, target)
      if target:sub(1, 1) ~= "#" and target:sub(1, 5) ~= "data:" then
        return attribute .. embed_image(directory, target) .. '"'
      end
    end))
  end)
  source = source:gsub("url%(%s*#([%w_.:-]+)%s*%)", function(id)
    return "url(#" .. assert(ids[id], "Unknown SVG definition: " .. id) .. ")"
  end)

  local classes, timeline = "slide-diagram", ""
  if slide.layout == "overview" then
    classes = classes .. " workflow-overview"
  end
  if slide.animation then
    classes = classes .. " workflow-animated"
    local fragments = {}
    for index, step in ipairs(slide.animation.steps) do
      local overlays = {}
      for _, id in ipairs(step.overlays) do
        overlays[#overlays + 1] = '<use href="#' .. assert(ids[id], "Missing overlay " .. id) .. '"/>'
      end
      fragments[#fragments + 1] = string.format(
        '<g class="fragment custom workflow-step" data-fragment-index="%d" data-step="%s">%s</g>',
        index - 1, step.id, table.concat(overlays))
    end
    local ending = assert(source:find("</svg>%s*$"), "Missing closing SVG tag in " .. path)
    source = source:sub(1, ending - 1) .. table.concat(fragments, "\n") .. source:sub(ending)
    local json = pandoc.json.encode(slide.animation):gsub("<", "\\u003c")
    timeline = '<p class="workflow-message" aria-live="polite"></p>' ..
      '<script type="application/json" class="workflow-timeline">' .. json .. '</script>'
  end
  return pandoc.RawBlock("html", '<div class="' .. classes .. '" data-namespace="' .. namespace .. '">\n' .. source .. timeline .. '\n</div>')
end

local function escape(value)
  return (value:gsub("&", "&amp;"):gsub('"', "&quot;"):gsub("<", "&lt;"):gsub(">", "&gt;"))
end

local function opening(slide)
  local columns = {'<div class="opening-columns">'}
  for _, column in ipairs(slide.columns) do
    local image = '<img src="' .. embed_image("../", column.image) .. '" alt="' .. escape(column.alt) .. '">'
    if column.crop then
      local width, height = table.unpack(column.image_size)
      local top, bottom = table.unpack(column.crop)
      image = string.format('<div class="meme-crop" style="aspect-ratio:%d/%d;--crop-offset:%f%%">%s</div>',
                            width, bottom - top, -100 * top / height, image)
    else
      image = image:gsub("<img ", '<img class="board-illustration" ', 1)
    end
    columns[#columns + 1] = '<div class="opening-column"><h3>' .. escape(column.title) ..
      '</h3><p>' .. escape(column.text) .. '</p>' .. image .. '</div>'
  end
  columns[#columns + 1] = "</div>"
  return pandoc.RawBlock("html", table.concat(columns, "\n"))
end

local function presentation()
  local source = os.getenv("PRESENTATION_MODEL")
  local json = source and read_file(source) or pandoc.pipe("python3", {"../model.py"}, "")
  local model = pandoc.json.decode(json)
  local template = model.template
  local logo = template.logo
  local brand
  if logo then
    local logo_src = embed_image("../", logo.image)
    brand = string.format('<div class="deck-brand" style="top:%dpx;right:%dpx;width:%dpx"><img src="%s" alt="%s"></div>',
                          logo.top, logo.right, logo.width, logo_src, escape(logo.alt))
  end
  local blocks = {}
  for index, slide in ipairs(model.slides) do
    local classes = slide.layout and {slide.layout} or {}
    blocks[#blocks + 1] = pandoc.Header(2, pandoc.read(slide.title, "markdown").blocks[1].content,
                                       pandoc.Attr(slide.id, classes))
    if index == 1 then
      local color = type(template.background) == "string" and template.background or "transparent"
      blocks[#blocks + 1] = pandoc.RawBlock("html", '<style>:root{--r-background-color:' .. color .. '}</style>')
    end
    if brand then
      blocks[#blocks + 1] = pandoc.RawBlock("html", brand)
    end
    blocks[#blocks + 1] = slide.columns and opening(slide) or diagram(slide)
    blocks[#blocks + 1] = pandoc.Div(pandoc.read(slide.notes, "markdown").blocks, pandoc.Attr("", {"notes"}))
  end
  return blocks
end

function Div(div)
  if div.classes:includes("presentation-slides") then
    return presentation()
  end
end
