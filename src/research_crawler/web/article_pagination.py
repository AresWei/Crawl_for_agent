"""Recognize explicit same-article continuation links without requesting them."""
import re
from urllib.parse import parse_qsl, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup


_PAGE_KEYS={'page','pageno','page_no','pageindex','page_index'}
_NEXT_PAGE=re.compile(r'^(?:下一页|下页|下[一]?頁|next\s+page)[\s»›→>]*$',re.I)
_NEXT_ARTICLE=re.compile(r'下一篇|下篇|下一章|next\s+(?:article|post|story|chapter)',re.I)


def _origin(url):
    parsed=urlsplit(url)
    return parsed.scheme.lower(),(parsed.hostname or '').lower(),parsed.port or (443 if parsed.scheme=='https' else 80)


def _numbered_path(path):
    match=re.fullmatch(r'(.+?)/page/([0-9]{1,8})/?',path,re.I)
    if match:return match[1].rstrip('/'),int(match[2])
    match=re.fullmatch(r'(.+?)[_-]([0-9]{1,8})(\.(?:html?|shtml))',path,re.I)
    if match:return match[1]+match[3],int(match[2])
    return path.rstrip('/'),1


def _next_page_number(current,target):
    before,after=urlsplit(current),urlsplit(target)
    old_query=parse_qsl(before.query,keep_blank_values=True)
    new_query=parse_qsl(after.query,keep_blank_values=True)
    old_page=[(key,value) for key,value in old_query if key.lower() in _PAGE_KEYS]
    new_page=[(key,value) for key,value in new_query if key.lower() in _PAGE_KEYS]
    if before.path==after.path and len(old_page)<=1 and len(new_page)==1:
        if sorted((k,v) for k,v in old_query if k.lower() not in _PAGE_KEYS)!=sorted((k,v) for k,v in new_query if k.lower() not in _PAGE_KEYS):return None
        if old_page and old_page[0][0].lower()!=new_page[0][0].lower():return None
        old_number=old_page[0][1] if old_page else '1'
        new_number=new_page[0][1]
        if (re.fullmatch('[0-9]{1,8}',old_number) and re.fullmatch('[0-9]{1,8}',new_number)
                and int(new_number)==int(old_number)+1):
            return int(new_number)
    if sorted(old_query)==sorted(new_query):
        old_base,old_number=_numbered_path(before.path)
        new_base,new_number=_numbered_path(after.path)
        if old_base==new_base and new_number==old_number+1:return new_number
    return None


def article_next_links(document, current_url, excluded_domains=()):
    """One unambiguous continuation, or an explicit reason for not following it."""
    receipt={'scope':'same_origin_explicit_article_next','candidates':[],'skipped':[],
             'queued':[],'coverage':{'complete':True,'reason':None}}
    if not current_url.startswith(('http://','https://')):return receipt
    soup=BeautifulSoup(document,'lxml')
    articles=soup.select('article,[itemtype*="Article"]', limit=2)
    declared=soup.select_one('meta[property="og:type"][content="article"]')
    if len(articles)!=1 and declared is None:return receipt
    base=urljoin(current_url,soup.base.get('href','')) if soup.base else current_url
    origin=_origin(current_url)
    accepted={}
    for node in soup.select('a[href],link[rel][href]'):
        rel={str(value).lower() for value in node.get('rel',[])}
        label=' '.join(filter(None,[node.get_text(' ',strip=True),node.get('aria-label',''),node.get('title','')])).strip()
        if _NEXT_ARTICLE.search(label):continue
        explicit='next' in rel or any(_NEXT_PAGE.fullmatch(value.strip()) for value in
            (node.get_text(' ',strip=True),node.get('aria-label',''),node.get('title','')))
        if not explicit:continue
        try:
            target=urldefrag(urljoin(base,node['href']))[0]
            parsed=urlsplit(target)
            target_origin=_origin(target)
        except ValueError:
            receipt['skipped'].append({'reason':'malformed_target'})
            continue
        reason=None
        if parsed.username or parsed.password:
            receipt['skipped'].append({'reason':'unsupported_target'})
            continue
        if parsed.scheme not in {'http','https'}:reason='unsupported_target'
        elif target_origin!=origin:reason='cross_origin'
        elif target==urldefrag(current_url)[0]:reason='same_page'
        number=_next_page_number(current_url,target) if reason is None else None
        if reason is None and number is None:reason='same_article_pagination_unproven'
        if reason:
            receipt['skipped'].append({'url':target,'reason':reason})
            continue
        accepted[target]={'url':target,'page_number':number,'signal':'rel_next' if 'next' in rel else 'next_page_label'}
    receipt['candidates']=list(accepted.values())
    if len(accepted)>1:
        receipt['coverage']={'complete':False,'reason':'ambiguous_article_next'}
    elif accepted and any(origin[1]==domain or origin[1].endswith('.'+domain) for domain in excluded_domains):
        receipt['coverage']={'complete':False,'reason':'article_pagination_url_filter'}
    return receipt
