import { useState, useEffect, useMemo } from "react";
import { useLang } from "../../../contexts/LangContext";

import styles from "./Articles.module.css";
import { Article } from "./components/Article";
import { get_articles } from "../../../api/articles";
import { ArticlesSvg, GlobeSvg, ContactsSvg } from "../../../assets/icons";

const CATEGORY_ORDER = [
    "Ефірні олії",
    "Суміші олій",
    "Дифузори",
    "Набори",
    "Лімітована колекція",
    "Харчування (Nutrition)",
    "БАДи",
    "Догляд за собою",
    "Товари для дому",
    "Essential Oils",
    "Oil Blends",
    "Diffusers",
    "Kits & Collections",
    "Limited Collection",
    "Nutrition",
    "Supplements",
    "Personal Care",
    "Home Care",
];


const SUBTAG_ORDER = [
    "Стартові та олійні",
    "Косметика та догляд",
    "Здоров'я та БАДи",
    "Starter & Oil Kits",
    "Skincare & Care",
    "Wellness & Supplements",
];

const Articles = () => {
    const [search, setSearch] = useState("");
    const [articlesList, setArticlesList] = useState([]);
    const [loading, setLoading] = useState(true);
    const [activeTag, setActiveTag] = useState("Усі");
    const [activeSubTag, setActiveSubTag] = useState("Усі");
    const [activeSection, setActiveSection] = useState(null);
    const { t, lang } = useLang();
    const SECTION_DATA = {
        "products": { icon: ArticlesSvg },
        "kits": { icon: GlobeSvg },
        "docs": { icon: ContactsSvg }
    };

    // Adding text to sections
    Object.entries(SECTION_DATA).map(([key, data]) => {
        data.name = t("articles_section_data")?.[key]?.name ?? "name";
        data.desc = t("articles_section_data")?.[key]?.description ?? "description";
    });
    
    useEffect(() => {
        setActiveTag("Усі");
        setActiveSubTag("Усі");
        let cancelled = false;
        const fetchArticles = async (silent = false) => {
            try {
                if (!silent) setLoading(true);
                const response = await get_articles(lang);
                if (response.ok && !cancelled) {
                    const data = await response.json();
                    setArticlesList(data);
                }
            } catch (err) {
                console.error("Failed to load articles", err);
            } finally {
                if (!cancelled && !silent) setLoading(false);
            }
        };
        fetchArticles(false);

        const intervalId = setInterval(() => {
            if (document.visibilityState === "visible") {
                fetchArticles(true);
            }
        }, 3 * 60 * 1000);

        const onVisible = () => {
            if (document.visibilityState === "visible") {
                fetchArticles(true);
            }
        };
        document.addEventListener("visibilitychange", onVisible);

        return () => {
            cancelled = true;
            clearInterval(intervalId);
            document.removeEventListener("visibilitychange", onVisible);
        };
    }, [lang]);

    const visibleSections = useMemo(() => {
        return Object.keys(SECTION_DATA).filter(
            (key) => articlesList.some((a) => a.section === key)
        );
    }, [articlesList]);

    // Якщо у бібліотеці лише один розділ («Продукти»), відкриваємо його одразу без зайвого кліку
    useEffect(() => {
        if (!loading && activeSection === null && visibleSections.length === 1) {
            setActiveSection(visibleSections[0]);
        }
    }, [loading, activeSection, visibleSections]);

    const sectionArticles = useMemo(() => {
        if (!activeSection) return [];
        return articlesList.filter(a => a.section === activeSection);
    }, [articlesList, activeSection]);

    // Отримуємо унікальні категорії у логічному порядку
    const categories = useMemo(() => {
        const tags = Array.from(new Set(sectionArticles.map(a => a.tag).filter(Boolean)));
        tags.sort((a, b) => {
            const ia = CATEGORY_ORDER.indexOf(a);
            const ib = CATEGORY_ORDER.indexOf(b);
            if (ia !== -1 && ib !== -1) return ia - ib;
            if (ia !== -1) return -1;
            if (ib !== -1) return 1;
            return a.localeCompare(b);
        });
        return ["Усі", ...tags];
    }, [sectionArticles]);

    // Підкатегорії всередині обраної категорії (наприклад, для «Набори»: Стартові / Косметика / Здоров'я)
    const subCategories = useMemo(() => {
        if (activeTag === "Усі") return [];
        const subs = Array.from(
            new Set(
                sectionArticles
                    .filter(a => a.tag === activeTag && a.subtag)
                    .map(a => a.subtag)
            )
        );
        if (subs.length <= 1) return [];
        subs.sort((a, b) => {
            const ia = SUBTAG_ORDER.indexOf(a);
            const ib = SUBTAG_ORDER.indexOf(b);
            if (ia !== -1 && ib !== -1) return ia - ib;
            if (ia !== -1) return -1;
            if (ib !== -1) return 1;
            return a.localeCompare(b);
        });
        return ["Усі", ...subs];
    }, [sectionArticles, activeTag]);

    // Фільтруємо за категорією, підкатегорією та пошуком
    const filteredArticles = useMemo(() => {
        return sectionArticles.filter(data => {
            const matchTag = activeTag === "Усі" || data.tag === activeTag;
            const matchSubTag = activeSubTag === "Усі" || subCategories.length === 0 || data.subtag === activeSubTag;
            const matchSearch = search === "" || 
                (data.title && data.title.toLowerCase().includes(search.toLowerCase())) ||
                (data.short && data.short.toLowerCase().includes(search.toLowerCase())) ||
                (data.subtag && data.subtag.toLowerCase().includes(search.toLowerCase()));
            return matchTag && matchSubTag && matchSearch;
        });
    }, [sectionArticles, activeTag, activeSubTag, subCategories, search]);

    const handleSectionClick = (key) => {
        setActiveSection(key);
        setActiveTag("Усі");
        setActiveSubTag("Усі");
        setSearch("");
    };

    const handleTagClick = (tag) => {
        setActiveTag(tag);
        setActiveSubTag("Усі");
    };

    if (activeSection === null) {
        return (
            <div className={styles.wrapper}>
                <h1 className={styles.pageTitle}>{t("articles")}</h1>
                {loading ? (
                    <div style={{marginTop: "20px"}}>{t("loading")}</div>
                ) : (
                    <div className={styles.sectionsContainer}>
                        {Object.entries(SECTION_DATA).map(([key, data]) => {
                            const count = articlesList.filter(a => a.section === key).length;
                            if (count === 0) return null;
                            const SvgIcon = data.icon;
                            return (
                                <button key={key} className={styles.sectionBtn} onClick={() => handleSectionClick(key)}>
                                    <div className={styles.sectionImg}>
                                        <SvgIcon className={styles.Svg} />
                                    </div>
                                    <div className={styles.sectionText}>
                                        <h3>{data.name}</h3>
                                        <p>{data.desc} ({count})</p>
                                    </div>
                                    <div className={styles.sectionArrow}>
                                        <p>→</p>
                                    </div>
                                </button>
                            );
                        })}
                    </div>
                )}
            </div>
        );
    }

    return (
        <div className={styles.wrapper}>
            {visibleSections.length > 1 ? (
                <button className={styles.backBtn} onClick={() => setActiveSection(null)}>
                    {t("articles_back")}
                </button>
            ) : (
                <h1 className={styles.pageTitle}>{t("articles")}</h1>
            )}
            <input
                className={styles.input}
                type="text"
                name="search"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder={t("articles_search_placeholder")}
            />
            
            {!loading && categories.length > 1 && (
                <div className={styles.tagsContainer}>
                    {categories.map(tag => (
                        <button 
                            key={tag}
                            className={`${styles.tagBtn} ${activeTag === tag ? styles.activeTag : ""}`}
                            onClick={() => handleTagClick(tag)}
                        >
                            {tag === "Усі" ? t("articles_category_all") : tag}
                        </button>
                    ))}
                </div>
            )}

            {!loading && subCategories.length > 1 && (
                <div className={`${styles.tagsContainer} ${styles.subTagsContainer}`}>
                    {subCategories.map(sub => (
                        <button
                            key={sub}
                            className={`${styles.subTagBtn} ${activeSubTag === sub ? styles.activeSubTag : ""}`}
                            onClick={() => setActiveSubTag(sub)}
                        >
                            {sub === "Усі" ? t("articles_category_all") : sub}
                        </button>
                    ))}
                </div>
            )}

            <div className={styles.slider}>
                <div className={styles.articles}>
                    {loading ? (
                        <div style={{marginTop: "20px"}}>{t("loading")}</div>
                    ) : filteredArticles.length > 0 ? (
                        filteredArticles.map((data, index) => (
                            <Article data={data} key={index} />
                        ))
                    ) : (
                        <div style={{marginTop: "20px"}}>{t("nothing_found")}</div>
                    )}
                </div>
            </div>
        </div>
    );
}

export {Articles};