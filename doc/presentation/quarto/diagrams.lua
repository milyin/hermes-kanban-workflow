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

local function diagram(div)
  local path = assert(div.attributes.file, "An editable diagram needs a file")
  local namespace = assert(div.attributes.namespace, "An editable diagram needs an ID namespace")
  assert(namespace:match("^[%w-]+$"), "Invalid diagram ID namespace: " .. namespace)
  local directory = path:match("^(.*[/])") or ""
  local source = assert(read_file(path):match("(<svg[%s>].*</svg>)"), "Invalid SVG: " .. path)
  local ids = {}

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
  for name in (div.attributes.sequence or ""):gmatch("[^,%s]+") do
    assert(name:match("^[%w-]+$") and not seen[name], "Invalid or repeated overlay: " .. name)
    seen[name] = true
    local function use(part)
      local id = part .. "-" .. name
      return '<use href="#' .. assert(ids[id], "Missing SVG group in " .. path .. ": " .. id) .. '"/>'
    end
    for _, part in ipairs({"trigger", "flow"}) do
      fragments[#fragments + 1] = string.format(
        '<g class="fragment custom workflow-step" data-fragment-index="%d" data-step="%s-%s">%s%s</g>',
        #fragments, name, part, use("highlight"), use(part))
    end
  end
  local ending = assert(source:find("</svg>%s*$"), "Missing closing SVG tag in " .. path)
  source = source:sub(1, ending - 1) .. table.concat(fragments, "\n") .. source:sub(ending)
  local classes = div.classes:includes("workflow-overview") and "slide-diagram workflow-overview" or "slide-diagram"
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

function Div(div)
  if div.classes:includes("editable-diagram") then
    return diagram(div)
  elseif div.classes:includes("narrative-notes") then
    return notes(assert(div.attributes.pane, "Speaker notes need a pane number"))
  end
end
