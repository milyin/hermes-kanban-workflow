-- Inline editable drawings and turn each named overlay into two Reveal fragments.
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

local image_types = {png = "image/png", svg = "image/svg+xml"}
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

local function diagram(div, titles)
  local path = assert(div.attributes.file, "An editable diagram needs a file")
  local namespace = assert(div.attributes.namespace, "An editable diagram needs an ID namespace")
  assert(namespace:match("^[%w-]+$"), "Invalid diagram ID namespace: " .. namespace)
  local directory = path:match("^(.*[/])") or ""
  local source = assert(read_file(path):match("(<svg[%s>].*</svg>)"), "Invalid SVG: " .. path)
  local view_width = div.attributes["view-width"]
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
  local ids, board_states = {}, {}

  for group in source:gmatch("<g%s[^>]*>") do
    local state = group:match('%sdata%-board="([%w-]+)"')
    if state then
      local id = assert(group:match('%sid="([^"]+)"'), "A board state needs an SVG group ID in " .. path)
      board_states[id] = state
    end
  end

  source = source:gsub('(%s+id%s*=%s*")([^"]+)"', function(attribute, id)
    assert(ids[id] == nil, "Duplicate SVG ID in " .. path .. ": " .. id)
    ids[id] = namespace .. "-" .. id
    return attribute .. ids[id] .. '"'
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

  local fragments, seen = {}, {}
  local board = "empty"
  local function use(id)
    return '<use href="#' .. assert(ids[id], "Missing SVG group in " .. path .. ": " .. id) .. '"/>'
  end
  local function add_fragment(step, group, contents, title)
    board = board_states[group] or board
    fragments[#fragments + 1] = string.format(
      '<g class="fragment custom workflow-step" data-fragment-index="%d" data-step="%s" data-board="%s" data-title="%s">%s</g>',
      #fragments, step, board, title, contents)
  end

  for name in (div.attributes.sequence or ""):gmatch("[^,%s]+") do
    assert(name:match("^[%w-]+$") and not seen[name], "Invalid or repeated overlay: " .. name)
    seen[name] = true
    local title = pandoc.utils.stringify(assert(titles[name], "Missing workflow title for " .. name))
    title = title:gsub("&", "&amp;"):gsub('"', "&quot;"):gsub("<", "&lt;"):gsub(">", "&gt;")
    local action = "action-" .. name
    if ids[action] then
      add_fragment(name, action, use(action), title)
    else
      local highlight = use("highlight-" .. name)
      for _, part in ipairs({"trigger", "flow"}) do
        local group = part .. "-" .. name
        add_fragment(name .. "-" .. part, group, highlight .. use(group), title)
      end
    end
  end
  local ending = assert(source:find("</svg>%s*$"), "Missing closing SVG tag in " .. path)
  source = source:sub(1, ending - 1) .. table.concat(fragments, "\n") .. source:sub(ending)
  local classes = "slide-diagram"
  if div.classes:includes("workflow-overview") then
    classes = classes .. " workflow-overview"
  end
  if #fragments > 0 then
    classes = classes .. " workflow-animated"
  end
  return pandoc.RawBlock("html", '<div class="' .. classes .. '">\n' .. source .. '\n</div>')
end

local function notes(pane)
  local narrative = read_file("../narrative.md")
  local start = assert(narrative:find("\n## Pane " .. pane .. " ", 1, true), "Unknown pane: " .. pane)
  local next_pane = narrative:find("\n## Pane ", start + 1, true) or (#narrative + 1)
  local content = narrative:sub(start, next_pane - 1)
  local timing = assert(content:match("%*%*Timing%*%* ([^\n]+)"), "Missing timing for pane " .. pane)
  local speech = assert(content:match("\n### Speaker notes\n%s*> (.-)%s*$"), "Missing notes for pane " .. pane)
  speech = speech:gsub("\n> ?", "\n")
  local blocks = pandoc.read("**" .. timing .. "**\n\n" .. speech, "markdown").blocks
  return pandoc.Div(blocks, pandoc.Attr("", {"notes"}))
end

function Pandoc(document)
  local titles = document.meta["workflow-titles"] or {}
  return document:walk({Div = function(div)
    if div.classes:includes("editable-diagram") then
      return diagram(div, titles)
    elseif div.classes:includes("narrative-notes") then
      return notes(assert(div.attributes.pane, "Speaker notes need a pane number"))
    end
  end})
end
