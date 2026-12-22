(function () {
    function customEditDropdownButton(props) {
        const [open, setOpen] = React.useState(false);
        const [menuPos, setMenuPos] = React.useState(null);
        const [hoveredIdx, setHoveredIdx] = React.useState(null);
        const [, forceUpdate] = React.useReducer(function (x) {
            return x + 1;
        }, 0);
        const wrapperRef = React.useRef(null);
        const buttonRef = React.useRef(null);
        const menuRef = React.useRef(null);

        React.useEffect(function () {
            const node = props.node;
            if (!node || typeof node.addEventListener !== 'function') return;
            function onDataChanged() {
                forceUpdate();
            }
            node.addEventListener('dataChanged', onDataChanged);
            return function () {
                if (typeof node.removeEventListener === 'function') {
                    node.removeEventListener('dataChanged', onDataChanged);
                }
            };
        }, [props.node]);

        const rowData =
            (props.node && props.node.data) || props.data || {};
        const generatedFiles = Array.isArray(rowData.generated)
            ? rowData.generated
            : [];
        const hasGenerated = generatedFiles.length > 0;

        React.useLayoutEffect(function () {
            if (!open || !buttonRef.current) return;

            function updatePosition() {
                const rect = buttonRef.current.getBoundingClientRect();
                const estimatedHeight = 185;
                const spaceBelow = window.innerHeight - rect.bottom;
                const dropUp = spaceBelow < estimatedHeight && rect.top > estimatedHeight;
                const right = Math.max(8, window.innerWidth - rect.right);

                setMenuPos(
                    dropUp
                        ? {
                              bottom: window.innerHeight - rect.top + 5,
                              top: 'auto',
                              right: right,
                          }
                        : {
                              top: rect.bottom + 5,
                              bottom: 'auto',
                              right: right,
                          }
                );
            }

            updatePosition();
            window.addEventListener('resize', updatePosition);
            return function () {
                window.removeEventListener('resize', updatePosition);
            };
        }, [open]);

        React.useEffect(function () {
            if (!open) return;

            function handleClickOutside(e) {
                const inWrapper = wrapperRef.current && wrapperRef.current.contains(e.target);
                const inMenu = menuRef.current && menuRef.current.contains(e.target);
                if (!inWrapper && !inMenu) {
                    setOpen(false);
                }
            }

            function handleScroll() {
                setOpen(false);
            }

            function handleKeyDown(e) {
                if (e.key === 'Escape') setOpen(false);
            }

            document.addEventListener('mousedown', handleClickOutside);
            window.addEventListener('scroll', handleScroll, true);
            document.addEventListener('keydown', handleKeyDown);
            return function () {
                document.removeEventListener('mousedown', handleClickOutside);
                window.removeEventListener('scroll', handleScroll, true);
                document.removeEventListener('keydown', handleKeyDown);
            };
        }, [open]);

        function handleSelect(target) {
            setOpen(false);
            window.dash_clientside.set_props('edit-click-store', {
                data: { db_id: props.node.id, target: target },
            });
        }

        function handleDownloadNetcdf() {
            if (!hasGenerated) return;
            setOpen(false);
            window.dash_clientside.set_props('ocean-sites-download-nc-store', {
                data: { db_id: props.node.id, ts: Date.now() },
            });
        }

        const menuItems = [
            { target: 'metadata', icon: '✏️', label: 'Metadata' },
            { target: 'step-1', icon: '📄', label: 'Data Files' },
            { target: 'step-2', icon: '📎', label: 'Supplemental Files' },
        ];

        const menuNode =
            open && menuPos
                ? React.createElement(
                      'div',
                      {
                          ref: menuRef,
                          style: {
                              position: 'fixed',
                              top: menuPos.top,
                              bottom: menuPos.bottom,
                              right: menuPos.right,
                              background: '#1e1e1e',
                              border: '1px solid #00b4d8',
                              borderRadius: '6px',
                              boxShadow: '0 4px 16px rgba(0, 180, 216, 0.25)',
                              minWidth: '215px',
                              padding: '4px 0',
                              zIndex: 99999,
                              fontFamily: "'JetBrains Mono', 'Fira Code', monospace",
                          },
                      },
                      menuItems.map(function (item, idx) {
                          const isHovered = hoveredIdx === idx;
                          return React.createElement(
                              'div',
                              {
                                  key: item.target,
                                  onClick: function () {
                                      handleSelect(item.target);
                                  },
                                  onMouseEnter: function () {
                                      setHoveredIdx(idx);
                                  },
                                  onMouseLeave: function () {
                                      setHoveredIdx(null);
                                  },
                                  style: {
                                      display: 'flex',
                                      alignItems: 'center',
                                      gap: '10px',
                                      padding: '8px 14px',
                                      fontSize: '12.5px',
                                      fontWeight: '600',
                                      fontFamily: "'JetBrains Mono', 'Fira Code', monospace",
                                      color: '#e6e6e6',
                                      cursor: 'pointer',
                                      backgroundColor: isHovered
                                          ? 'rgba(0, 180, 216, 0.14)'
                                          : 'transparent',
                                      whiteSpace: 'nowrap',
                                  },
                              },
                              React.createElement('span', null, item.icon),
                              React.createElement('span', null, item.label)
                          );
                      }),
                      React.createElement('div', {
                          style: {
                              height: '1px',
                              backgroundColor: 'rgba(0, 180, 216, 0.25)',
                              margin: '4px 0',
                          },
                      }),
                      React.createElement(
                          'div',
                          {
                              onClick: handleDownloadNetcdf,
                              onMouseEnter: function () {
                                  if (hasGenerated) setHoveredIdx('download-nc');
                              },
                              onMouseLeave: function () {
                                  setHoveredIdx(null);
                              },
                              title: hasGenerated
                                  ? 'Download metadata-patched NetCDF (.nc)'
                                  : 'Open Metadata and click Save to generate the patched NetCDF first',
                              style: {
                                  display: 'flex',
                                  alignItems: 'center',
                                  gap: '10px',
                                  padding: '8px 14px',
                                  fontSize: '12.5px',
                                  fontWeight: '600',
                                  fontFamily: "'JetBrains Mono', 'Fira Code', monospace",
                                  color: hasGenerated ? '#38d9a9' : '#666',
                                  cursor: hasGenerated ? 'pointer' : 'not-allowed',
                                  backgroundColor:
                                      hasGenerated && hoveredIdx === 'download-nc'
                                          ? 'rgba(56, 217, 169, 0.12)'
                                          : 'transparent',
                                  whiteSpace: 'nowrap',
                              },
                          },
                          React.createElement(
                              'span',
                              null,
                              hasGenerated
                                  ? 'Download Edited NetCDF'
                                  : 'Edited NetCDF Not Ready'
                          )
                      )
                  )
                : null;

        const hasPortal =
            typeof window.ReactDOM !== 'undefined' &&
            typeof window.ReactDOM.createPortal === 'function';

        return React.createElement(
            'div',
            {
                ref: wrapperRef,
                style: {
                    position: 'relative',
                    display: 'inline-block',
                    zIndex: open ? 1000 : 1,
                },
            },
            React.createElement(
                'button',
                {
                    ref: buttonRef,
                    onClick: function () {
                        setOpen(function (o) {
                            return !o;
                        });
                    },
                    style: {
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: '4px',
                        background: 'rgba(255,255,255,0.04)',
                        border: '2px solid #666',
                        borderRadius: '4px',
                        color: '#aaa',
                        cursor: 'pointer',
                        fontSize: '12px',
                        fontWeight: '500',
                        padding: '2px 6px',
                        whiteSpace: 'nowrap',
                    },
                },
                'Edit ',
                React.createElement(
                    'span',
                    {
                        style: {
                            fontSize: '9px',
                            opacity: 0.6,
                            display: 'inline-block',
                            transform: open ? 'rotate(180deg)' : 'rotate(0deg)',
                            transition: 'transform 0.15s',
                        },
                    },
                    '▾'
                )
            ),
            menuNode &&
                (hasPortal
                    ? window.ReactDOM.createPortal(menuNode, document.body)
                    : menuNode)
        );
    }

    const ns = (window.dashAgGridComponentFunctions =
        window.dashAgGridComponentFunctions || {});
    Object.defineProperty(ns, 'EditDropdownButton', {
        configurable: true,
        enumerable: true,
        get: function () {
            return customEditDropdownButton;
        },
        set: function () {},
    });
})();